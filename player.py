import concurrent.futures
import difflib
import json
import os
import queue
import subprocess
import threading
import time
import urllib.parse

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
from ytmusicapi import YTMusic

BASE_DIR = "/home/soham/yt-assistant"
PROFILE_DIR = os.path.join(BASE_DIR, "chrome_profile")
CREDENTIALS_FILE = os.path.join(BASE_DIR, "credentials.json")
BROWSER_AUTH_FILE = os.path.join(BASE_DIR, "browser.json")
CHROMIUM_PATH = "/usr/bin/chromium"
LOGIN_DEBUG_SCREENSHOT = "/tmp/ytm_login_debug.png"
YTM_HOME = "https://music.youtube.com"
CLEAN_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"
)
GOOGLE_LOGIN_URL = (
    "https://accounts.google.com/ServiceLogin"
    "?service=youtube&continue=https%3A%2F%2Fmusic.youtube.com%2F"
)


def _ensure_credentials_template():
    if not os.path.exists(CREDENTIALS_FILE):
        with open(CREDENTIALS_FILE, "w", encoding="utf-8") as f:
            json.dump({"email": "", "password": ""}, f, indent=2)
            f.write("\n")
        try:
            os.chmod(CREDENTIALS_FILE, 0o600)
        except OSError:
            pass


def _load_credentials():
    _ensure_credentials_template()
    email = os.environ.get("YTM_EMAIL", "").strip()
    password = os.environ.get("YTM_PASSWORD", "").strip()
    if email and password:
        return email, password

    try:
        with open(CREDENTIALS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not email:
            email = str(data.get("email", "")).strip()
        if not password:
            password = str(data.get("password", "")).strip()
    except (OSError, json.JSONDecodeError) as e:
        print(f"Warning: could not read {CREDENTIALS_FILE}: {e}")
    return email, password


class MusicPlayer:
    """Browser-based YouTube Music player using Playwright + Chromium."""

    def __init__(self, auth_file=BROWSER_AUTH_FILE):
        self.auth_file = auth_file
        self._yt_search = YTMusic()
        self._yt_auth = None
        if os.path.exists(auth_file):
            try:
                self._yt_auth = YTMusic(auth_file)
            except Exception:
                self._yt_auth = None

        self._volume = 80.0
        self._muted = False
        self._saved_volume = None
        self._playlists_cache = None

        self._cmd_queue = queue.Queue()
        self._ready = threading.Event()
        self._init_error = None
        self._stopped = False

        # Playwright objects live exclusively on the worker thread
        self._playwright = None
        self._context = None
        self._page = None

        self._thread = threading.Thread(target=self._browser_loop, name="YTM-Browser", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=180)
        if self._init_error is not None:
            raise self._init_error

    # ------------------------------------------------------------------
    # Worker thread plumbing (Playwright sync API is single-thread bound)
    # ------------------------------------------------------------------
    def _run(self, fn, *args, timeout=45, **kwargs):
        if self._stopped:
            return None
        fut = concurrent.futures.Future()
        self._cmd_queue.put((fn, args, kwargs, fut))
        return fut.result(timeout=timeout)

    def _browser_loop(self):
        try:
            self._init_browser()
        except Exception as e:
            self._init_error = e
            self._ready.set()
            return

        self._ready.set()

        while True:
            item = self._cmd_queue.get()
            if item is None:
                break
            fn, args, kwargs, fut = item
            if fut.set_running_or_notify_cancel():
                try:
                    result = fn(*args, **kwargs)
                    fut.set_result(result)
                except Exception as e:
                    fut.set_exception(e)

        self._cleanup_browser()

    def _cleanup_stale_profile(self):
        pattern = f"--user-data-dir={PROFILE_DIR}"
        try:
            subprocess.run(["pkill", "-TERM", "-f", "--", pattern], check=False)
            time.sleep(0.8)
            chk = subprocess.run(["pgrep", "-f", "--", pattern], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            if chk.returncode == 0:
                subprocess.run(["pkill", "-KILL", "-f", "--", pattern], check=False)
                time.sleep(0.3)
        except OSError:
            pass

        for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            lock_path = os.path.join(PROFILE_DIR, lock_name)
            try:
                os.unlink(lock_path)
            except FileNotFoundError:
                pass
            except OSError:
                pass

    def _init_browser(self):
        os.makedirs(PROFILE_DIR, exist_ok=True)
        self._cleanup_stale_profile()
        is_headless = os.environ.get("YTM_HEADLESS", "1") != "0"

        args = [
            "--autoplay-policy=no-user-gesture-required",
            "--disable-blink-features=AutomationControlled",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-translate",
        ]
        if is_headless:
            args.insert(0, "--headless=new")

        print(f"Launching Chromium ({'headless' if is_headless else 'headed'})...")
        self._playwright = sync_playwright().start()
        self._context = self._playwright.chromium.launch_persistent_context(
            user_data_dir=PROFILE_DIR,
            executable_path=CHROMIUM_PATH,
            headless=is_headless,
            ignore_default_args=["--enable-automation", "--mute-audio"],
            user_agent=CLEAN_UA,
            args=args,
            viewport={"width": 1280, "height": 720},
        )
        self._context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )

        pages = self._context.pages
        self._page = pages[0] if pages else self._context.new_page()
        self._page.set_default_timeout(15000)

        self._open_and_ensure_login()

        def _block_heavy_assets(route):
            req = route.request
            if req.resource_type in ("image", "font") and "accounts.google.com" not in req.url:
                route.abort()
            else:
                route.continue_()

        self._context.route("**/*", _block_heavy_assets)

    def _cleanup_browser(self):
        try:
            if self._context is not None:
                self._context.close()
        except Exception:
            pass
        try:
            if self._playwright is not None:
                self._playwright.stop()
        except Exception:
            pass
        self._context = None
        self._playwright = None
        self._page = None

    # ------------------------------------------------------------------
    # Login & consent helpers
    # ------------------------------------------------------------------
    def _dismiss_consent(self):
        page = self._page
        try:
            for label in ("Accept all", "Reject all", "I agree", "Got it"):
                btn = page.get_by_role("button", name=label)
                if btn.count() > 0 and btn.first.is_visible():
                    btn.first.click(timeout=3000)
                    time.sleep(0.5)
                    return
        except Exception:
            pass

    def _is_signed_in(self):
        page = self._page
        try:
            return bool(
                page.evaluate(
                    """() => {
                        const signIn = document.querySelector(
                            "a.sign-in-link, ytd-button-renderer a[href*='ServiceLogin']"
                        );
                        if (signIn && signIn.offsetParent !== null) return false;
                        const avatar = document.querySelector(
                            "ytmusic-settings-button #avatar-btn, "
                            + "button#avatar-btn, "
                            + "img[alt*='Avatar' i], "
                            + "ytmusic-settings-button tp-yt-paper-icon-button, "
                            + "ytmusic-settings-button button"
                        );
                        if (avatar && avatar.offsetParent !== null) return true;
                        const navReady = !!document.querySelector("ytmusic-nav-bar, ytmusic-guide-section-renderer");
                        if (navReady && !signIn && location.hostname === 'music.youtube.com') return true;
                        return false;
                    }"""
                )
            )
        except Exception:
            return False

    def _open_and_ensure_login(self):
        page = self._page
        try:
            page.goto(YTM_HOME, wait_until="commit", timeout=45000)
            # Wait for the YouTube Music nav bar to settle (Pi 3 cold boot can take ~25s)
            deadline = time.time() + 35.0
            while time.time() < deadline:
                self._dismiss_consent()
                try:
                    ready = page.evaluate(
                        """() => {
                            const hasSignIn = !!document.querySelector("a.sign-in-link, ytd-button-renderer a[href*='ServiceLogin']");
                            const hasAvatar = !!document.querySelector(
                                "ytmusic-settings-button #avatar-btn, button#avatar-btn, "
                                + "img[alt*='Avatar' i], ytmusic-settings-button button"
                            );
                            return hasSignIn || hasAvatar;
                        }"""
                    )
                    if ready:
                        break
                except Exception:
                    pass
                time.sleep(1.0)
        except Exception as e:
            print(f"Warning: initial navigation to {YTM_HOME} failed: {e}")

        if self._is_signed_in():
            print("YouTube Music: already signed in via persistent profile.")
            return

        email, password = _load_credentials()
        if not email or not password:
            print(
                f"YouTube Music: not signed in and no credentials configured. "
                f"Add email/password to {CREDENTIALS_FILE} or set YTM_EMAIL/YTM_PASSWORD."
            )
            return

        print(f"Signing into Google account ({email})...")
        try:
            page.goto(GOOGLE_LOGIN_URL, wait_until="commit", timeout=45000)

            email_input = page.locator('#identifierId, input[name="identifier"]:visible, input[type="email"]:visible').first
            email_input.wait_for(state="visible", timeout=35000)
            email_input.fill(email)

            next_btn = page.locator("#identifierNext").first
            if next_btn.count() > 0 and next_btn.is_visible():
                next_btn.click()
            else:
                email_input.press("Enter")

            pw_input = page.locator('input[name="Passwd"]:visible, input[type="password"]:visible').first
            pw_input.wait_for(state="visible", timeout=35000)
            time.sleep(0.4)
            pw_input.fill(password)

            pw_next = page.locator("#passwordNext").first
            if pw_next.count() > 0 and pw_next.is_visible():
                pw_next.click()
            else:
                pw_input.press("Enter")

            page.wait_for_url("**/music.youtube.com/**", timeout=45000)
            time.sleep(1.5)
            self._dismiss_consent()
            print("YouTube Music: sign-in succeeded.")
        except Exception as e:
            print(f"YouTube Music sign-in failed: {e}")
            try:
                page.screenshot(path=LOGIN_DEBUG_SCREENSHOT)
                print(f"Saved login debug screenshot to {LOGIN_DEBUG_SCREENSHOT}")
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Low-level <video> helpers (run on worker thread)
    # ------------------------------------------------------------------
    def _apply_audio_state(self):
        page = self._page
        vol = max(0.0, min(1.0, self._volume / 100.0))
        muted = bool(self._muted)
        return page.evaluate(
            """({vol, muted}) => {
                const v = document.querySelector('video');
                if (!v) return false;
                v.volume = vol;
                v.muted = muted;
                return true;
            }""",
            {"vol": vol, "muted": muted},
        )

    def _ensure_playing(self):
        page = self._page
        vol = max(0.0, min(1.0, self._volume / 100.0))
        muted = bool(self._muted)
        return page.evaluate(
            """async ({vol, muted}) => {
                const v = document.querySelector('video');
                if (!v) return {hasVideo: false};
                v.volume = vol;
                v.muted = muted;
                try {
                    if (v.paused) await v.play();
                } catch (e) {}
                return {
                    hasVideo: true,
                    paused: v.paused,
                    readyState: v.readyState,
                    currentTime: v.currentTime,
                    volume: v.volume,
                    muted: v.muted,
                    url: location.href,
                };
            }""",
            {"vol": vol, "muted": muted},
        )

    def _skip_ad_if_any(self):
        try:
            skip = self._page.locator("button.ytp-skip-ad-button, button.ytp-ad-skip-button")
            if skip.count() > 0 and skip.first.is_visible():
                skip.first.click(timeout=1000)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Internal browser actions (run on worker thread)
    # ------------------------------------------------------------------
    def _has_ytmusic_app(self):
        try:
            return bool(
                self._page.evaluate(
                    "() => location.hostname === 'music.youtube.com' && !!document.querySelector('ytmusic-app')"
                )
            )
        except Exception:
            return False

    def _spa_play_video_id(self, video_id, t0):
        page = self._page
        if not self._has_ytmusic_app():
            return None

        dispatched = page.evaluate(
            """(vid) => {
                const app = document.querySelector('ytmusic-app');
                if (!app) return false;
                app.dispatchEvent(new CustomEvent('yt-navigate', {
                    bubbles: true,
                    composed: true,
                    detail: {
                        endpoint: {
                            watchEndpoint: {
                                videoId: vid,
                                watchEndpointMusicSupportedConfigs: {
                                    watchEndpointMusicConfig: {
                                        musicVideoType: 'MUSIC_VIDEO_TYPE_ATV'
                                    }
                                }
                            }
                        }
                    }
                }));
                return true;
            }""",
            video_id,
        )
        if not dispatched:
            return None

        tried_load_video = False
        deadline = time.time() + 12.0
        while time.time() < deadline:
            elapsed = time.time() - t0
            self._skip_ad_if_any()
            info = page.evaluate(
                """async ({vid, vol, muted}) => {
                    const mp = document.getElementById('movie_player');
                    let curVid = '';
                    try {
                        curVid = (mp && mp.getVideoData) ? (mp.getVideoData().video_id || '') : '';
                    } catch (e) {}
                    const urlMatches = location.href.includes(vid);
                    const switched = (curVid === vid) || urlMatches;
                    const v = document.querySelector('video');
                    if (!v) return {hasVideo: false, switched, curVid};
                    v.volume = vol;
                    v.muted = muted;
                    if (switched && v.paused) {
                        try { await v.play(); } catch (e) {}
                    }
                    return {
                        hasVideo: true,
                        switched,
                        curVid,
                        paused: v.paused,
                        readyState: v.readyState,
                        currentTime: v.currentTime,
                        volume: v.volume,
                        muted: v.muted,
                        url: location.href,
                    };
                }""",
                {"vid": video_id, "vol": max(0.0, min(1.0, self._volume / 100.0)), "muted": bool(self._muted)},
            )
            if info and info.get("switched") and info.get("hasVideo") and (
                info.get("readyState", 0) >= 2 or info.get("currentTime", 0) > 0
            ):
                print(f"Started in {time.time() - t0:.2f}s (SPA)")
                return info

            if not tried_load_video and elapsed >= 5.0 and not (info and info.get("switched")):
                tried_load_video = True
                try:
                    page.evaluate(
                        """(vid) => {
                            const mp = document.getElementById('movie_player');
                            if (mp && mp.loadVideoById) mp.loadVideoById(vid);
                        }""",
                        video_id,
                    )
                except Exception:
                    pass

            time.sleep(0.35)
        return None

    def _nav_and_play_video_id(self, video_id):
        t0 = time.time()
        spa_state = self._spa_play_video_id(video_id, t0)
        if spa_state is not None:
            return spa_state

        page = self._page
        url = f"{YTM_HOME}/watch?v={video_id}"
        page.goto(url, wait_until="commit", timeout=45000)
        page.wait_for_selector("video", state="attached", timeout=45000)

        # Wait for stream metadata / readyState to progress (cold Pi 3 buffer can take ~25s)
        deadline = time.time() + 35.0
        while time.time() < deadline:
            self._skip_ad_if_any()
            state = self._ensure_playing()
            if state and state.get("hasVideo") and (
                state.get("readyState", 0) >= 2 or state.get("currentTime", 0) > 0
            ):
                print(f"Started in {time.time() - t0:.2f}s (full nav)")
                return state
            time.sleep(0.6)
        state = self._ensure_playing()
        print(f"Started in {time.time() - t0:.2f}s (full nav)")
        return state

    def _search_and_play_in_browser(self, query):
        page = self._page
        search_url = f"{YTM_HOME}/search?q={urllib.parse.quote(query)}"
        page.goto(search_url, wait_until="commit", timeout=45000)

        play_btn = page.locator(
            "ytmusic-shelf-renderer ytmusic-responsive-list-item-renderer "
            "ytmusic-item-thumbnail-overlay-renderer ytmusic-play-button-renderer, "
            "ytmusic-card-shelf-renderer ytmusic-play-button-renderer"
        ).first
        play_btn.wait_for(state="visible", timeout=35000)
        play_btn.click()
        page.wait_for_selector("video", state="attached", timeout=35000)
        time.sleep(1.0)
        self._apply_audio_state()
        return True

    def _scrape_playlists_in_browser(self):
        page = self._page
        page.goto(f"{YTM_HOME}/library/playlists", wait_until="commit", timeout=45000)
        try:
            page.wait_for_selector("ytmusic-two-row-item-renderer", state="attached", timeout=25000)
        except PlaywrightTimeoutError:
            pass
        time.sleep(1.5)
        items = page.evaluate(
            """() => {
                const cards = Array.from(document.querySelectorAll('ytmusic-two-row-item-renderer'));
                const out = [];
                for (const card of cards) {
                    const link = card.querySelector('a.yt-simple-endpoint[href*="list="]');
                    const titleEl = card.querySelector('.title a, .title');
                    if (link && titleEl) {
                        const title = titleEl.textContent.trim();
                        const href = link.getAttribute('href') || '';
                        if (title && href) out.push({title, href});
                    }
                }
                return out;
            }"""
        )
        parsed = []
        for item in (items or []):
            href = item.get("href", "")
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            pid = qs.get("list", [""])[0]
            parsed.append({"title": item["title"], "playlistId": pid, "href": href})
        return parsed

    def _spa_play_playlist(self, playlist_id, shuffle=False, first_video_id=None):
        if not playlist_id or not self._has_ytmusic_app():
            return False
        t0 = time.time()
        page = self._page
        params = "wAEB8gECKAE%3D" if shuffle else ""
        dispatched = page.evaluate(
            """({pid, params, firstVid}) => {
                const app = document.querySelector('ytmusic-app');
                if (!app) return false;
                let endpoint;
                if (firstVid) {
                    endpoint = {
                        watchEndpoint: {
                            videoId: firstVid,
                            playlistId: pid,
                        }
                    };
                    if (params) endpoint.watchEndpoint.params = params;
                } else {
                    const wp = {playlistId: pid};
                    if (params) wp.params = params;
                    endpoint = {watchPlaylistEndpoint: wp};
                }
                app.dispatchEvent(new CustomEvent('yt-navigate', {
                    bubbles: true,
                    composed: true,
                    detail: {endpoint}
                }));
                return true;
            }""",
            {"pid": playlist_id, "params": params, "firstVid": first_video_id or ""},
        )
        if not dispatched:
            return False

        tried_load_pl = False
        deadline = time.time() + 25.0
        while time.time() < deadline:
            elapsed = time.time() - t0
            self._skip_ad_if_any()
            info = page.evaluate(
                """async ({pid, firstVid, vol, muted}) => {
                    const mp = document.getElementById('movie_player');
                    let curList = '';
                    let curVid = '';
                    try {
                        curList = (mp && mp.getPlaylistId) ? (mp.getPlaylistId() || '') : '';
                        curVid = (mp && mp.getVideoData) ? (mp.getVideoData().video_id || '') : '';
                    } catch (e) {}
                    const urlMatches = location.href.includes(pid) || (firstVid && location.href.includes(firstVid));
                    const switched = (curList === pid) || (firstVid && curVid === firstVid) || urlMatches;
                    const v = document.querySelector('video');
                    if (!v) return {hasVideo: false, switched, curList, curVid};
                    v.volume = vol;
                    v.muted = muted;
                    if (switched && v.paused) {
                        try { await v.play(); } catch (e) {}
                    }
                    return {
                        hasVideo: true,
                        switched,
                        curList,
                        curVid,
                        paused: v.paused,
                        readyState: v.readyState,
                        currentTime: v.currentTime,
                    };
                }""",
                {
                    "pid": playlist_id,
                    "firstVid": first_video_id or "",
                    "vol": max(0.0, min(1.0, self._volume / 100.0)),
                    "muted": bool(self._muted),
                },
            )
            if info and info.get("switched") and info.get("hasVideo") and not info.get("paused", True) and (
                info.get("readyState", 0) >= 2 or info.get("currentTime", 0) > 0
            ):
                if shuffle:
                    self._click_bar_shuffle()
                print(f"Playlist started in {time.time() - t0:.2f}s (SPA)")
                return True

            if not tried_load_pl and elapsed >= 5.0 and not (info and info.get("switched")):
                tried_load_pl = True
                try:
                    page.evaluate(
                        """({pid, shuffle, firstVid}) => {
                            const mp = document.getElementById('movie_player');
                            if (!mp) return;
                            if (firstVid && mp.loadVideoById) {
                                mp.loadVideoById(firstVid);
                            } else if (mp.loadPlaylist) {
                                mp.loadPlaylist({listType: 'playlist', list: pid});
                                if (shuffle && mp.setShuffle) mp.setShuffle(true);
                            }
                        }""",
                        {"pid": playlist_id, "shuffle": bool(shuffle), "firstVid": first_video_id or ""},
                    )
                except Exception:
                    pass

            time.sleep(0.35)
        return False

    def _play_playlist_href(self, href, shuffle=False):
        page = self._page
        full_url = href if href.startswith("http") else f"{YTM_HOME}/{href.lstrip('/')}"
        page.goto(full_url, wait_until="commit", timeout=45000)
        time.sleep(2.5)

        if shuffle:
            shuf_btn = page.locator(
                "ytmusic-responsive-header-renderer button[aria-label*='Shuffle' i], "
                "ytmusic-detail-header-renderer button[aria-label*='Shuffle' i], "
                "yt-button-renderer:has-text('Shuffle')"
            ).first
            if shuf_btn.count() > 0 and shuf_btn.is_visible():
                shuf_btn.click()
                page.wait_for_selector("video", state="attached", timeout=35000)
                time.sleep(0.8)
                self._apply_audio_state()
                return True

        play_btn = page.locator(
            "ytmusic-responsive-header-renderer button[aria-label*='Play' i], "
            "ytmusic-detail-header-renderer button[aria-label*='Play' i], "
            "ytmusic-play-button-renderer.ytmusic-detail-header-renderer, "
            "yt-button-renderer:has-text('Play')"
        ).first
        play_btn.wait_for(state="visible", timeout=35000)
        play_btn.click()
        page.wait_for_selector("video", state="attached", timeout=35000)
        time.sleep(0.8)
        self._apply_audio_state()

        if shuffle:
            self._click_bar_shuffle()
        return True

    def _click_bar_shuffle(self):
        return bool(
            self._page.evaluate(
                """() => {
                    const btn = document.querySelector('ytmusic-player-bar .shuffle, ytmusic-player-bar button[aria-label*="Shuffle" i]');
                    if (btn) { btn.click(); return true; }
                    return false;
                }"""
            )
        )

    # ------------------------------------------------------------------
    # Public API (matches previous MusicPlayer contract)
    # ------------------------------------------------------------------
    def get_state(self):
        """Return diagnostic playback state from the active browser tab."""
        def _op():
            page = self._page
            return page.evaluate(
                """() => {
                    const v = document.querySelector('video');
                    if (!v) return {url: location.href, hasVideo: false};
                    return {
                        url: location.href,
                        hasVideo: true,
                        paused: v.paused,
                        muted: v.muted,
                        volume: v.volume,
                        readyState: v.readyState,
                        currentTime: v.currentTime,
                        duration: v.duration,
                    };
                }"""
            )
        return self._run(_op, timeout=10)

    def get_volume(self):
        return float(self._volume)

    def set_volume(self, level):
        level = max(0.0, min(100.0, float(level)))
        self._volume = level
        self._run(self._apply_audio_state, timeout=10)

    def change_volume(self, delta):
        self.set_volume(self._volume + float(delta))

    def set_mute(self, muted):
        self._muted = bool(muted)
        self._run(self._apply_audio_state, timeout=10)

    def duck(self):
        current = self.get_volume()
        self._saved_volume = current
        target = min(current, 15.0)
        if target < current:
            self.set_volume(target)

    def unduck(self):
        if self._saved_volume is not None:
            saved = self._saved_volume
            self._saved_volume = None
            self.set_volume(saved)

    def play_song(self, query):
        video_id = None
        try:
            results = self._yt_search.search(query, filter="songs", limit=1)
            if not results:
                results = self._yt_search.search(query, limit=1)
            if results and "videoId" in results[0]:
                track = results[0]
                video_id = track["videoId"]
                title = track.get("title", "Unknown")
                artist = track["artists"][0]["name"] if track.get("artists") else ""
                print(f"Playing: {title} - {artist}")
        except Exception as e:
            print(f"ytmusicapi search failed, falling back to browser search: {e}")

        if video_id:
            try:
                state = self._run(self._nav_and_play_video_id, video_id, timeout=95)
                if state and state.get("hasVideo"):
                    return True
            except Exception as e:
                print(f"Direct watch navigation failed: {e}")
                return False

        try:
            return bool(self._run(self._search_and_play_in_browser, query, timeout=95))
        except Exception as e:
            print(f"Browser search fallback failed: {e}")
            return False

    def _get_playlists(self, force_refresh=False):
        if self._playlists_cache is not None and not force_refresh:
            return self._playlists_cache

        playlists = []
        if self._yt_auth is not None:
            try:
                raw = self._yt_auth.get_library_playlists(limit=50) or []
                playlists = [
                    {
                        "title": p["title"],
                        "playlistId": p["playlistId"],
                        "href": f"playlist?list={p['playlistId']}",
                    }
                    for p in raw
                    if p.get("title") and p.get("playlistId")
                ]
            except Exception as e:
                print(f"ytmusicapi playlist lookup failed, falling back to browser: {e}")

        if not playlists:
            try:
                playlists = self._run(self._scrape_playlists_in_browser, timeout=40) or []
            except Exception as e:
                print(f"Browser playlist scrape failed: {e}")

        self._playlists_cache = playlists
        return playlists

    def play_playlist(self, name, shuffle=False):
        playlists = self._get_playlists()
        if not playlists:
            print("No playlists found in your library.")
            return False

        def find_match(pls):
            titles = [p["title"] for p in pls]
            m = difflib.get_close_matches(name, titles, n=1, cutoff=0.4)
            if not m:
                m = [t for t in titles if name.lower() in t.lower()]
            return m

        matches = find_match(playlists)
        if not matches:
            playlists = self._get_playlists(force_refresh=True)
            matches = find_match(playlists)
        if not matches:
            print(f"No playlist matching '{name}'. Available: {[p['title'] for p in playlists]}")
            return False

        chosen = next(p for p in playlists if p["title"] == matches[0])
        mode_str = " (shuffled)" if shuffle else ""
        print(f"Loading playlist: {chosen['title']}{mode_str}")

        pid = chosen.get("playlistId", "")
        if not pid and chosen.get("href"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(chosen["href"]).query)
            pid = qs.get("list", [""])[0]

        if pid:
            first_vid = None
            if self._yt_auth is not None:
                try:
                    pl_data = self._yt_auth.get_playlist(pid, limit=20)
                    tracks = [t.get("videoId") for t in pl_data.get("tracks", []) if t.get("videoId")]
                    if tracks:
                        import random as _random
                        first_vid = _random.choice(tracks) if shuffle else tracks[0]
                except Exception as e:
                    print(f"Playlist track prefetch skipped: {e}")

            try:
                if self._run(self._spa_play_playlist, pid, shuffle=shuffle, first_video_id=first_vid, timeout=40):
                    return True
            except Exception as e:
                print(f"SPA playlist start failed, falling back to full nav: {e}")

        try:
            return bool(self._run(self._play_playlist_href, chosen["href"], shuffle=shuffle, timeout=95))
        except Exception as e:
            print(f"Failed to start playlist '{chosen['title']}': {e}")
            return False

    def shuffle_queue(self):
        def _op():
            if self._click_bar_shuffle():
                print("Shuffled current queue.")
                return True
            return False
        self._run(_op, timeout=10)

    def pause(self):
        def _op():
            self._page.evaluate("() => { const v = document.querySelector('video'); if (v) v.pause(); }")
        self._run(_op, timeout=10)

    def resume(self):
        self._run(self._ensure_playing, timeout=10)

    def toggle_pause(self):
        def _op():
            self._page.evaluate(
                """async () => {
                    const v = document.querySelector('video');
                    if (!v) return;
                    if (v.paused) { try { await v.play(); } catch (e) {} }
                    else v.pause();
                }"""
            )
        self._run(_op, timeout=10)

    def stop(self):
        def _op():
            self._page.evaluate(
                """() => {
                    const v = document.querySelector('video');
                    if (v) { v.pause(); v.currentTime = 0; }
                }"""
            )
        self._run(_op, timeout=10)

    def next_track(self):
        def _op():
            page = self._page
            clicked = page.evaluate(
                """() => {
                    const btn = document.querySelector(
                        'ytmusic-player-bar .next-button, ytmusic-player-bar button[aria-label*="Next" i]'
                    );
                    if (btn) { btn.click(); return true; }
                    return false;
                }"""
            )
            if not clicked:
                page.keyboard.press("Shift+N")
            time.sleep(0.5)
            self._apply_audio_state()
        self._run(_op, timeout=15)

    def prev_track(self):
        def _op():
            page = self._page
            clicked = page.evaluate(
                """() => {
                    const btn = document.querySelector(
                        'ytmusic-player-bar .previous-button, ytmusic-player-bar button[aria-label*="Previous" i]'
                    );
                    if (btn) { btn.click(); return true; }
                    return false;
                }"""
            )
            if not clicked:
                page.keyboard.press("Shift+P")
            time.sleep(0.5)
            self._apply_audio_state()
        self._run(_op, timeout=15)

    def shutdown(self):
        if self._stopped:
            return
        self._stopped = True
        self._cmd_queue.put(None)
        if self._thread.is_alive():
            self._thread.join(timeout=15)
