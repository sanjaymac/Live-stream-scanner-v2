"""Streamlit Cloud entrypoint — same app as live_app.py in the local project.

Dashboard secrets are copied into the environment before the adapters load:
``HTTPS_PROXY`` (only if this host cannot reach TikTok directly) and
``TIKTOK_SIGNER_URL`` (to use a remote signer instead of the local one).
"""

import os as _os

try:
    import streamlit as _st

    for _key in ("HTTPS_PROXY", "TIKTOK_SIGNER_URL"):
        try:
            _value = _st.secrets.get(_key)
        except Exception:
            _value = None
        if _value and not _os.environ.get(_key):
            _os.environ[_key] = str(_value)
except Exception:
    pass

# GitHub's web uploader refuses folders in some browsers; when only the root
# files were uploaded, unpack bundle.zip (adapters + modules) next to this file.
import zipfile
from pathlib import Path as _Path

_here = _Path(__file__).resolve().parent
_bundle = _here / "bundle.zip"
if _bundle.exists() and not (_here / "live_platforms").exists():
    try:
        with zipfile.ZipFile(_bundle) as _z:
            _z.extractall(_here)
    except Exception:
        pass

import asyncio
import base64
import io
import json
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import pandas as pd
import requests
import streamlit as st
from PIL import Image, ImageOps

from live_platforms import LIVE_PLATFORMS
from live_platforms.base import LiveFilters, fmt_uptime, fmt_viewers

import copy_ui
import monitor

st.set_page_config(page_title="Live Sports Search", page_icon="🔴", layout="wide")
monitor.init()   # resumes a previously running watch before the first render

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
REFERERS = {
    "kick": "https://kick.com/",
    "twitch": "https://www.twitch.tv/",
    "youtube": "https://www.youtube.com/",
    "tiktok": "https://www.tiktok.com/",
    "facebook": "https://www.facebook.com/",
}
PLATFORM_NAMES = {"kick": "Kick", "twitch": "Twitch", "youtube": "YouTube",
                  "tiktok": "TikTok", "facebook": "Facebook"}
PLATFORM_COLORS = {"kick": "#53fc18", "twitch": "#9146ff", "youtube": "#ff0000",
                   "tiktok": "#00f2ea", "facebook": "#1877f2"}
BETA_PLATFORMS = {"tiktok", "facebook"}
CARDS_PER_PAGE = 12
PAGE_SIZES = (8, 12, 16, 20)
CARDS_KEY = "cards_per_page"

# Instagram-style lazy loading.  The grid renders only the first N cards; a
# 1px sentinel below the last row watches its own position in the app viewport
# and clicks the real "Load more" button once it scrolls into view.  The button
# stays on screen as a fallback for browsers that block parent-frame access.
AUTOLOAD_JS = """
<script>
(() => {
  const LABEL = __LABEL__;
  const app = window.parent;
  const state = app.__lazyScroll || (app.__lazyScroll = {last: 0});
  let visible = false;
  let since = 0;
  let armed = false;

  function findButton() {
    try {
      const buttons = app.document.querySelectorAll("button");
      for (const b of buttons) {
        const text = (b.innerText || b.textContent || "").trim();
        if (text.includes(LABEL) && !b.disabled) return b;
      }
    } catch (err) {}
    return null;
  }

  try {
    app.addEventListener("scroll", () => { armed = true; }, true);
  } catch (err) {}

  let el = null;
  try { el = window.frameElement; } catch (err) {}
  try {
    if (el && app.IntersectionObserver) {
      const io = new app.IntersectionObserver((entries) => {
        for (const e of entries) {
          const on = e.isIntersecting && e.intersectionRect.height > 0;
          if (on && !visible) { visible = true; since = Date.now(); }
          if (!on) visible = false;
        }
      }, { rootMargin: "0px 0px -50px 0px" });
      io.observe(el);
    }
  } catch (err) {}

  setInterval(() => {
    if (!el || !el.isConnected || !visible || !armed) return;
    const now = Date.now();
    if (now - since < 350 || now - state.last < 1500) return;
    const btn = findButton();
    if (!btn) return;
    armed = false;
    state.last = now;
    btn.click();
  }, 300);
})();
</script>
"""

DEFAULTS = ["kick", "twitch"]

AGE_WINDOWS = {
    "Any": "any",
    "Started < 30 minutes ago": "30m",
    "Started < 2 hours ago": "2h",
    "Started < 6 hours ago": "6h",
    "Started < 24 hours ago": "24h",
}
SORTS = {
    "Relevance": "relevance",
    "Most viewers": "viewers",
    "Recently started": "newest",
    "Longest running": "oldest",
}
RESULT_KEYS = ("play_key", "gallery_visible", "pick")
MODULES = ["🔍 Search", "📡 Monitoring"]
MON_KEYWORDS_KEY = "mon_keywords"
MON_PLATFORMS_KEY = "mon_platforms"
MON_INTERVAL_KEY = "mon_interval"
NEW_PILL = ("<span style='background:#f59e0b;color:#111;padding:2px 8px;"
            "border-radius:4px;font-size:11px;font-weight:700;"
            "letter-spacing:.05em;white-space:nowrap;'>NEW</span>")
HIDDEN_CSS = ("<style>[class*='st-key-mon_hidden_']"
              "{display:none !important;}</style>")
LIVE_BADGE = ("<span style='background:#e11d48;color:#fff;padding:2px 8px;"
              "border-radius:4px;font-size:11px;font-weight:700;"
              "letter-spacing:.07em;white-space:nowrap;'>● LIVE</span>")


def current_filters() -> LiveFilters:
    return LiveFilters(
        sort=SORTS.get(st.session_state.get("q_sort", "Relevance"), "relevance"),
        min_viewers=int(st.session_state.get("q_viewers", 0) or 0),
        age=AGE_WINDOWS.get(st.session_state.get("q_age", "Any"), "any"),
        category=st.session_state.get("q_category", "").strip(),
    )


def pname(slug: str) -> str:
    name = PLATFORM_NAMES.get(slug, str(slug).title())
    return f"{name} (beta)" if slug in BETA_PLATFORMS else name


def cards_per_page() -> int:
    """Grid page size from the sidebar (4-column grid, so multiples of 4)."""
    try:
        value = int(st.session_state.get(CARDS_KEY, CARDS_PER_PAGE))
    except (TypeError, ValueError):
        return CARDS_PER_PAGE
    return value if value in PAGE_SIZES else CARDS_PER_PAGE


def scroll_count(key: str, sig, total: int) -> int:
    """How many cards to render.

    ``sig`` fingerprints the current result set: when it changes (new search,
    new filter, new sort, different chunk size) the list starts over at one
    page, exactly like opening an Instagram profile.  Otherwise the count is
    kept between reruns, so scrolling can keep appending.
    """
    per = cards_per_page()
    box = st.session_state.get(key)
    if not isinstance(box, dict) or box.get("sig") != sig:
        box = {"sig": sig, "n": per}
    n = int(box.get("n") or per)
    n = min(max(n, per), total) if total else 0
    box["n"] = n
    st.session_state[key] = box
    return n


def grow_count(key: str, total: int) -> None:
    """Append one more page to the visible slice."""
    per = cards_per_page()
    box = st.session_state.get(key) or {}
    box["n"] = min(int(box.get("n") or per) + per, total)
    st.session_state[key] = box


def autoload(button_text: str, nonce: str) -> None:
    """1px sentinel that clicks the matching button when it scrolls into view."""
    html = AUTOLOAD_JS.replace("__LABEL__", json.dumps(button_text))
    st.iframe(html.replace("<script>", f"<script>/*{nonce}*/"), height=1)


def more_footer(key: str, total: int, shown: int, label: str,
                noun: str) -> None:
    """'Showing X of Y' line plus the load-more button and scroll sentinel."""
    per = cards_per_page()
    rest = total - shown
    st.markdown(
        f"<div style='text-align:center;padding:4px 0 6px;font-size:14px;'>"
        f"Showing <b>{shown}</b> of {total} {noun}"
        + (" · scroll for more" if rest > 0 else "") + "</div>",
        unsafe_allow_html=True)
    if rest <= 0:
        return
    if st.button(f"⬇ {label} ({min(per, rest)} more)",
                 key=f"{key}_more", width="stretch"):
        grow_count(key, total)
        st.rerun()
    autoload(label, nonce=f"{key}-{shown}")


def to_slugs(values) -> list[str]:
    out: list[str] = []
    for value in values or []:
        if value in LIVE_PLATFORMS:
            out.append(value)
        else:
            for slug, name in PLATFORM_NAMES.items():
                if name == value and slug not in out:
                    out.append(slug)
    return out


def num(x) -> int:
    v = pd.to_numeric(x, errors="coerce")
    return 0 if pd.isna(v) else int(v)


def badge_html(platform: str) -> str:
    color = PLATFORM_COLORS.get(platform, "#6b7280")
    return (
        f"<div style='display:flex;gap:6px;align-items:center;'>"
        f"<span style='background:{color};color:{'#0b0e13' if platform in ('kick', 'tiktok') else '#fff'};"
        f"padding:2px 9px;border-radius:999px;font-size:11.5px;font-weight:700;"
        f"letter-spacing:.02em;white-space:nowrap;'>{pname(platform)}</span>"
        f"{LIVE_BADGE}</div>"
    )


def parent_hosts() -> list[str]:
    try:
        host = (st.context.headers.get("Host") or "").split(":")[0]
    except Exception:
        host = ""
    hosts = [host, "localhost", "127.0.0.1"]
    return [h for i, h in enumerate(hosts) if h and h not in hosts[:i]]


def embed_link(platform: str, embed_url: str) -> str:
    """Twitch's player only renders for parent hosts passed in the URL."""
    if not embed_url or platform != "twitch":
        return embed_url
    parts = urlsplit(embed_url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k != "parent"]
    query += [("parent", host) for host in parent_hosts()]
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(query), parts.fragment))


@st.cache_data(ttl=300, max_entries=1500, show_spinner=False)
def cover(url: str, platform: str) -> bytes | None:
    if not url:
        return None
    try:
        r = requests.get(url, timeout=8, headers={
            "User-Agent": UA,
            "Referer": REFERERS.get(platform, "https://www.google.com/"),
        })
        if r.status_code != 200 or not r.content:
            return None
        im = Image.open(io.BytesIO(r.content)).convert("RGB")
        im = ImageOps.fit(im, (640, 360), method=Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=82)
        return buf.getvalue()
    except Exception:
        return None


def prefetch_covers(df: pd.DataFrame) -> None:
    """Warm the cover cache in parallel so the grid renders without stalls."""
    pairs = [(str(r["thumbnail"]), str(r["platform"])) for _, r in df.iterrows()
             if r.get("thumbnail")]
    if len(pairs) < 2:
        return
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda p: cover(*p), pairs))


def show_cover(url: str, platform: str):
    data = cover(url, platform)
    if data:
        st.image(data, width="stretch")
    else:
        st.markdown(
            "<div style='width:100%;aspect-ratio:16/9;border-radius:8px;"
            "background:#2b2f36;color:#9aa0a6;font-size:12px;display:flex;"
            "align-items:center;justify-content:center;'>offline thumbnail</div>",
            unsafe_allow_html=True,
        )


def player_url(platform: str, embed_url: str) -> str:
    """Muted autoplay URL used by the hover preview; "" = no preview."""
    if not embed_url:
        return ""
    if platform == "youtube":
        sep = "&" if "?" in embed_url else "?"
        return f"{embed_url}{sep}autoplay=1&mute=1&playsinline=1&rel=0"
    if platform == "twitch":
        url = embed_link(platform, embed_url)
        parts = urlsplit(url)
        query = [(k, v) for k, v in parse_qsl(parts.query) if k != "mute"]
        query += [("muted", "true"), ("autoplay", "true")]
        return urlunsplit((parts.scheme, parts.netloc, parts.path,
                           urlencode(query), parts.fragment))
    if platform == "kick":
        sep = "&" if "?" in embed_url else "?"
        return f"{embed_url}{sep}autoplay=true&muted=true"
    return ""   # TikTok has no live player embed


HOVER_HTML = """<style>
html,body{margin:0;padding:0;background:transparent;overflow:hidden}
#b{position:relative;width:100%;border-radius:8px;overflow:hidden;background:#000}
#b img{display:block;width:100%;aspect-ratio:16/9;object-fit:cover}
</style>
<div id="b"><img src="data:image/jpeg;base64,__IMG__" alt=""></div>
<script>
const box=document.getElementById('b');
const SRC="__SRC__";
const ME='h'+Math.random().toString(36).slice(2);
let timer=null;
function fit(){const h=Math.ceil(box.getBoundingClientRect().height);
  if(window.frameElement)window.frameElement.style.height=h+'px';}
/* Chrome refuses muted autoplay to iframes whose creator document is a
   sandboxed component.  Install a tiny player builder in the app page
   itself, so the iframe is created from the page's own context. */
function page(){try{const w=window.parent;
  if(!w.__hoverPlay){
    const s=w.document.createElement('script');
    /* Twitch keeps the player black below 320px wide, so the overlay
       grows to 320x180 and clamps itself inside the viewport. */
    s.textContent='(function(){var f=null,o=null;'+
      'window.__hoverPlay=function(src,r,who){if(f){f.remove();f=null;}'+
      'var cw=Math.max(r[2],320),ch=Math.max(Math.round(cw*9/16),Math.round(r[3]));'+
      'var cx=r[0]+r[2]/2,cy=r[1]+r[3]/2;'+
      'var l=Math.min(Math.max(cx-cw/2,8),Math.max(window.innerWidth-cw-8,8));'+
      'var t=Math.min(Math.max(cy-ch/2,8),Math.max(window.innerHeight-ch-8,8));'+
      'var x=document.createElement("iframe");x.src=src;'+
      'x.allow="autoplay; encrypted-media; picture-in-picture";'+
      'x.allowFullscreen=true;'+
      'x.style.cssText="position:fixed;border:0;background:#000;"+'+
      '"border-radius:8px;z-index:2147483000;left:"+l+"px;top:"+t+'+
      '"px;width:"+cw+"px;height:"+ch+"px";'+
      'o=who;f=x;document.body.appendChild(x);'+
      'x.addEventListener("mouseleave",function(){window.__hoverStop(who);});};'+
      'window.__hoverStop=function(who){if(f&&o===who){f.remove();f=null;o=null;}};'+
      'window.__hoverOwner=function(){return o;};'+
      'window.addEventListener("scroll",function(){if(f){f.remove();f=null;o=null;}},'+
      '{passive:true});})();';
    w.document.head.appendChild(s);}
  return w;}catch(e){return null;}}
function start(){if(timer)return;
  timer=setTimeout(function(){timer=null;
    const w=page();if(!w||!w.__hoverPlay)return;
    const el=window.frameElement;if(!el)return;
    const r=el.getBoundingClientRect();
    try{w.__hoverPlay(SRC,[r.left,r.top,r.width,r.height],ME);}catch(e){}
    fit();},120);}
box.addEventListener('mouseenter',start);
box.addEventListener('mouseleave',function(){
  if(timer){clearTimeout(timer);timer=null;}});
addEventListener('resize',fit);fit();
setInterval(function(){
  if(!window.frameElement||!window.frameElement.isConnected){
    try{window.parent.__hoverStop(ME);}catch(e){}}},1000);
</script>"""



def hover_cover(r) -> None:
    """Thumbnail that plays the live stream muted while the cursor is on it."""
    if not st.session_state.get("hover_preview", True):
        show_cover(r["thumbnail"], r["platform"])
        return
    src = player_url(r["platform"], r.get("embed_url", ""))
    data = cover(r["thumbnail"], r["platform"])
    if not src or not data:
        show_cover(r["thumbnail"], r["platform"])
        return
    html = (HOVER_HTML.replace("__IMG__", base64.b64encode(data).decode("ascii"))
            .replace("__SRC__", src))
    st.iframe(html, height=170)


async def run_search(keyword, limit, selected, on_update, filters):
    tasks = {}
    for name in selected:
        coro = LIVE_PLATFORMS[name].search(keyword, limit, filters=filters)
        tasks[asyncio.create_task(asyncio.wait_for(coro, timeout=120))] = name

    rows, errors = [], {}
    while tasks:
        done, _ = await asyncio.wait(list(tasks), return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            name = tasks.pop(task)
            try:
                streams = task.result()
                rows.extend(streams)
                on_update(name, len(streams), None)
            except asyncio.TimeoutError:
                errors[name] = "timeout (120s)"
                on_update(name, 0, "timeout")
            except Exception as exc:
                msg = str(exc)[:160] or type(exc).__name__
                errors[name] = msg
                on_update(name, 0, msg)
    return rows, errors


def fmt_started(ts) -> str:
    if not ts:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.gmtime(int(ts)))
    except (TypeError, ValueError, OSError):
        return ""


def build_frame(rows) -> pd.DataFrame:
    df = pd.DataFrame([{
        "key": f"{s.platform}:{s.id}",
        "platform": s.platform,
        "platform_name": pname(s.platform),
        "live": "● LIVE",
        "title": s.title,
        "author": s.author,
        "viewers": num(s.viewers),
        "category": s.category,
        "language": (s.language or "").upper(),
        "started": fmt_started(s.started_ts),
        "started_ts": num(s.started_ts),
        "uptime": fmt_uptime(s.started_ts),
        "url": s.url,
        "thumbnail": s.thumbnail,
        "embed_url": s.embed_url,
    } for s in rows]).drop_duplicates(subset=["key"])

    df["rank"] = df.groupby("platform", sort=False).cumcount()
    return df


def refine(df: pd.DataFrame, platforms, query) -> pd.DataFrame:
    out = df[df["platform"].isin(platforms)] if platforms else df.iloc[0:0]
    if query:
        q = query.strip().lower()
        mask = (out["title"].str.lower().str.contains(q, regex=False, na=False)
                | out["author"].str.lower().str.contains(q, regex=False, na=False)
                | out["category"].str.lower().str.contains(q, regex=False, na=False))
        out = out[mask]
    return out


def order_frame(df: pd.DataFrame, sort: str) -> pd.DataFrame:
    if sort == "newest":
        out = df.sort_values("started_ts", ascending=False, kind="stable")
    elif sort == "oldest":
        out = df[df["started_ts"] > 0].sort_values("started_ts", kind="stable")
    elif sort == "viewers":
        out = df.sort_values("viewers", ascending=False, kind="stable")
    else:  # relevance: interleave the platforms (1st of each, then 2nd, ...)
        out = df.sort_values(["rank", "platform"], kind="stable")
    return out.reset_index(drop=True)


def player_panel(df: pd.DataFrame) -> None:
    key = st.session_state.get("play_key")
    if not key:
        return
    row = df[df["key"] == key]
    if row.empty:
        return
    r = row.iloc[0]

    st.markdown("### 🔴 Now Watching")
    left, right = st.columns([3, 1])
    with left:
        st.iframe(embed_link(r["platform"], r["embed_url"]),
                  height=420, width="stretch")
    with right:
        show_cover(r["thumbnail"], r["platform"])
        st.markdown(badge_html(r["platform"]), unsafe_allow_html=True)
        st.markdown(f"**{r['title']}**")
        st.caption(f"👤 {r['author'] or '—'} · 👀 {num(r['viewers']):,} watching\n\n"
                   f"📺 {r['category'] or '—'} · ⏱ live for {r['uptime'] or '—'}\n\n"
                   f"🌐 {r['language'] or '—'} · started {r['started'] or '—'} UTC")
        st.link_button("🔗 Open on " + pname(r["platform"]), r["url"], width="stretch")
        if st.button("✖ Close", width="stretch"):
            st.session_state.pop("play_key", None)
            st.rerun()
    st.divider()


def gallery(df: pd.DataFrame) -> None:
    total = len(df)
    sig = (st.session_state.get("search_seq", 0), cards_per_page(), total,
           df["key"].iloc[0] if total else "")
    shown = scroll_count("gallery_visible", sig, total)

    chunk = df.iloc[:shown]
    prefetch_covers(chunk)

    for i in range(0, len(chunk), 4):
        cols = st.columns(4)
        for col, (_, r) in zip(cols, chunk.iloc[i:i + 4].iterrows()):
            with col:
                hover_cover(r)
                st.markdown(badge_html(r["platform"]), unsafe_allow_html=True)
                st.markdown(f"**{r['title'][:55]}{'…' if len(r['title']) > 55 else ''}**")
                st.caption(f"👤 {r['author'] or '—'}\n\n"
                           f"👀 {num(r['viewers']):,} · ⏱ {r['uptime'] or '—'}\n\n"
                           f"📺 {r['category'] or '—'}")
                b1, b2, b3 = st.columns(3)
                if b1.button("▶ Watch", key=f"p_{r['key']}", width="stretch",
                             help="Play inline"):
                    st.session_state.play_key = r["key"]
                    st.rerun()
                with b2:
                    copy_ui.copy_button(
                        [{"url": r["url"], "title": r["title"],
                          "platform": r["platform_name"]}],
                        label="📋", height=38, title="Copy this link")
                b3.markdown(
                    f"<a href='{r['url']}' target='_blank'>"
                    f"<button title='Open on {r['platform_name']}' "
                    f"style='width:100%;height:38px;border-radius:0.5rem;"
                    f"border:1px solid rgba(128,128,128,0.4);background:transparent;"
                    f"color:inherit;cursor:pointer;'>🔗 Open</button></a>",
                    unsafe_allow_html=True,
                )

    more_footer("gallery_visible", total, shown, "Load more streams",
                "live streams")


def platforms_key() -> str:
    """Fresh widget state per completed search, so a small previous result
    (e.g. one Twitch row) cannot pin the next search's platform filter."""
    return f"q_platforms_{st.session_state.get('search_seq', 0)}"


def query_key() -> str:
    return f"q_query_{st.session_state.get('search_seq', 0)}"


def prepare_new_search():
    for key in RESULT_KEYS:
        st.session_state.pop(key, None)


def clear_result_filters():
    for key in (platforms_key(), query_key()):
        st.session_state.pop(key, None)


def perform_search(keyword: str, limit: int, selected: list[str],
                   filters: LiveFilters) -> None:
    st.session_state.pop("ldf", None)
    status = st.empty()
    progress: dict[str, tuple[int, str | None]] = {p: (-1, None) for p in selected}

    def render():
        lines = []
        for name, (count, err) in progress.items():
            if err:
                lines.append(f"⚠️ **{pname(name)}** — {err}")
            elif count < 0:
                lines.append(f"⏳ **{pname(name)}** — finding live streams…")
            else:
                lines.append(f"✅ **{pname(name)}** — {count} live streams")
        status.markdown("\n\n".join(lines))

    render()

    def on_update(name, count, err):
        progress[name] = (count, err)
        render()

    try:
        rows, errors = asyncio.run(
            run_search(keyword, limit, selected, on_update, filters))
    except Exception as exc:
        rows, errors = [], {"all": str(exc)}
        st.error(f"Search failed: {exc}")

    if rows:
        st.session_state["ldf"] = build_frame(rows)
        st.session_state["lkw"] = keyword
        st.session_state["lerrors"] = errors
        st.session_state["lapplied"] = filters
        st.session_state["lsel"] = selected
        st.session_state["llimit"] = limit
        st.session_state["search_seq"] = st.session_state.get("search_seq", 0) + 1
        st.rerun()
    else:
        st.session_state["lerrors"] = errors
        st.warning("No live streams matched — loosen the filters or try another keyword.")


# ---------------------------------------------------------------- monitoring

def mon_keywords(raw: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for part in (raw or "").replace(",", "\n").splitlines():
        kw = part.strip()
        if kw and kw.lower() not in seen:
            seen.add(kw.lower())
            out.append(kw)
    return out


def mon_time(ts) -> str:
    try:
        return time.strftime("%H:%M:%S", time.localtime(int(ts)))
    except (TypeError, ValueError, OSError):
        return "—"


def mon_iso(ts) -> str:
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(int(ts)))
    except (TypeError, ValueError, OSError):
        return ""


def mon_age(ts, now=None) -> str:
    if not ts:
        return "—"
    delta = max(0, int((now or time.time()) - int(ts)))
    days, rem = divmod(delta, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {mins}m"
    if mins:
        return f"{mins}m"
    return f"{delta}s"


def mon_badge(platform: str, is_new: bool) -> str:
    html = badge_html(platform)
    return html[:-6] + (NEW_PILL if is_new else "") + "</div>"


@st.fragment(run_every="2s")
def monitor_ticker() -> None:
    """Cheap live status line; reruns the whole page when a sweep lands."""
    stat = monitor.status()
    if stat["version"] != st.session_state.get("_mon_version"):
        st.session_state["_mon_version"] = stat["version"]
        st.rerun(scope="app")
    if not stat["running"]:
        st.caption("⏹ Monitoring stopped — records are kept on disk.")
        return
    if stat["beat"] and time.time() - stat["beat"] > 90:
        st.warning("⚠️ Worker has not reported for over 90s — check monitor.log.")
    if stat["phase"] == "searching":
        st.caption(f"⏳ Sweeping — {stat['done']}/{stat['sources']} "
                   f"sources done · {stat['found']} live streams so far…")
        return
    interval = max(10, int(st.session_state.get(MON_INTERVAL_KEY, 30) or 30))
    wait = max(0, interval - (time.time() - (stat.get("last_run") or 0)))
    st.caption(f"🔁 Sweep {stat['runs']} done {mon_time(stat.get('last_run'))} in "
               f"{stat.get('last_duration', 0)}s · {stat['new']} new · "
               f"next in ~{int(wait)}s")


def mon_feed_card(r: dict, is_new: bool) -> None:
    hover_cover(r)
    st.markdown(mon_badge(r["platform"], is_new), unsafe_allow_html=True)
    st.markdown(f"**{r['title'][:55]}{'…' if len(r['title']) > 55 else ''}**")
    st.caption(f"👤 {r['author'] or '—'} · 👀 {num(r['viewers']):,}\n\n"
               f"🕒 first seen {mon_time(r['first_seen'])} "
               f"({mon_age(r['first_seen'])} ago)\n\n"
               f"📺 {r['category'] or '—'} · ⏱ {fmt_uptime(r['started_ts']) or '—'}\n\n"
               f"🔎 {' · '.join(r['keywords'])}")
    copy_ui.triage_buttons(r["key"], r["url"])
    if st.button("hide-piracy", key=f"mon_hidden_{r['key']}_p"):
        monitor.set_status(r["key"], "piracy")
        st.rerun()
    if st.button("hide-nonpiracy", key=f"mon_hidden_{r['key']}_n"):
        monitor.set_status(r["key"], "nonpiracy")
        st.rerun()
    st.markdown(f"[🔗 open on {pname(r['platform'])} ↗]({r['url']})")


def mon_feed(feed: list[dict], new_keys: set[str]) -> None:
    total = len(feed)
    shown = scroll_count("mon_visible", ("mon", cards_per_page()), total)

    chunk = feed[:shown]
    prefetch_covers(pd.DataFrame(chunk))
    for i in range(0, len(chunk), 4):
        cols = st.columns(4)
        for col, r in zip(cols, chunk[i:i + 4]):
            with col:
                mon_feed_card(r, r["key"] in new_keys)

    more_footer("mon_visible", total, shown, "Load more feed",
                "untriaged online · newest first")


def mon_review_row(r: dict) -> None:
    with st.container(border=True):
        left, right = st.columns([5, 1.5], vertical_alignment="center")
        with left:
            st.markdown(f"**{r['title'][:90]}**")
            offline = "" if r.get("online") else " · ⏸ offline"
            st.caption(f"{pname(r['platform'])} · 👤 {r['author'] or '—'} · "
                       f"👀 {num(r['viewers']):,} · first seen "
                       f"{mon_time(r['first_seen'])}{offline}")
            st.markdown(f"[{r['url']}]({r['url']})")
        with right:
            copy_ui.copy_button(
                [{"url": r["url"], "title": r["title"],
                  "platform": pname(r["platform"])}],
                label="📋 Copy URL", height=34)
            if st.button("↩ Back to feed", key=f"mon_undo_{r['key']}",
                         width="stretch"):
                monitor.set_status(r["key"], "open")
                st.rerun()


def mon_links(records: list[dict]) -> list[dict]:
    return [{"url": r["url"], "title": r["title"],
             "platform": pname(r["platform"])} for r in records]


def monitor_page() -> None:
    st.title("📡 Live Monitoring")
    st.caption("Watches a keyword set on the selected live platforms on an interval. "
               "New streams rise to the top; **🚨 Piracy** copies the URL and hides the row, "
               "**✅ Non-piracy** keeps it for review at the bottom. Nothing is deleted — "
               "removed streams and every URL stay stored and exportable.")
    st.markdown(HIDDEN_CSS, unsafe_allow_html=True)

    snap = monitor.snapshot()
    running = monitor.running()

    with st.sidebar:
        st.header("Monitoring")
        st.caption("🟢 running" if running else "⚪ stopped")
        kw_raw = st.text_area("Keywords", key=MON_KEYWORDS_KEY,
                              value=st.session_state.get(MON_KEYWORDS_KEY) or "football",
                              height=110,
                              help="One per line or comma-separated, e.g. "
                                   "football, uefa, champions league")
        platform_values = st.multiselect("Platforms", list(LIVE_PLATFORMS),
                                         default=DEFAULTS, format_func=pname,
                                         key=MON_PLATFORMS_KEY)
        interval = st.number_input("Sweep every (seconds)", min_value=10,
                                   max_value=600, value=30, step=5,
                                   key=MON_INTERVAL_KEY)
        keywords = mon_keywords(kw_raw)
        platforms = to_slugs(platform_values)
        c1, c2 = st.columns(2)
        if c1.button("▶ Start", type="primary", width="stretch",
                     disabled=running or not keywords or not platforms):
            monitor.start(keywords, platforms, int(interval))
            st.rerun()
        if c2.button("⏹ Stop", width="stretch", disabled=not running):
            monitor.stop()
            st.rerun()
        if running:
            monitor.configure(keywords, platforms, int(interval))
        st.caption(f"{len(keywords)} keyword(s) × {len(platforms)} platform(s) "
                   f"every {int(interval)}s. Sweeps run in the background, so you can "
                   f"switch modules while it watches.")

    records = list(snap["streams"].values())
    new_keys = set(snap["new_keys"])
    feed = sorted(
        (r for r in records if r["status"] == "open" and r.get("online")),
        key=lambda r: (r["first_seen"], r["viewers"]), reverse=True)
    piracy = sorted((r for r in records if r["status"] == "piracy"),
                    key=lambda r: (r.get("online", False), r["last_seen"]),
                    reverse=True)
    nonpiracy = sorted((r for r in records if r["status"] == "nonpiracy"),
                       key=lambda r: (r.get("online", False), r["last_seen"]),
                       reverse=True)
    removed = sorted((r for r in records if not r.get("online")),
                     key=lambda r: r.get("offline_ts") or 0, reverse=True)

    m1, m2, m3, m4, m5, m6 = st.columns(6)
    m1.metric("Tracked", len(records))
    m2.metric("Online now", sum(1 for r in records if r.get("online")))
    m3.metric("New last sweep", len(snap["new_keys"]))
    m4.metric("Piracy", len(piracy))
    m5.metric("Non-piracy", len(nonpiracy))
    m6.metric("Removed", len(removed))

    monitor_ticker()

    if snap.get("errors"):
        st.caption("⚠️ skipped: " + ", ".join(
            f"{k} ({v})" for k, v in snap["errors"].items()))

    if not records:
        st.info("No records yet. Set keywords on the left and press **▶ Start** — the "
                "first sweep runs immediately.")
        return

    st.subheader(f"🆕 Live feed — untriaged, newest first ({len(feed)})")
    if feed:
        mon_feed(feed, new_keys)
    else:
        st.success("Feed is clear — every online stream has been triaged.")

    with st.expander(f"🚨 Piracy — hidden ({len(piracy)})"):
        if not piracy:
            st.caption("Nothing marked piracy yet. Tap **🚨 Piracy** on a card to "
                       "copy its URL here.")
        else:
            copy_ui.copy_button(mon_links(piracy),
                                label=f"📋 Copy piracy URLs ({len(piracy)})")
            st.divider()
            for r in piracy[:60]:
                mon_review_row(r)

    with st.expander(f"🗄 Removed / offline — kept for the record ({len(removed)})"):
        if not removed:
            st.caption("No stream has gone offline yet. When one disappears it moves "
                       "here with its URL kept.")
        else:
            copy_ui.copy_button(mon_links(removed),
                                label=f"📋 Copy removed URLs ({len(removed)})")
            st.divider()
            for r in removed[:60]:
                status = {"piracy": "🚨 piracy", "nonpiracy": "✅ non-piracy"}.get(
                    r["status"], "open")
                st.markdown(f"**{r['title'][:80]}** · {pname(r['platform'])} · "
                            f"{status} · last seen {mon_time(r.get('last_seen'))}  \n"
                            f"[{r['url']}]({r['url']})")

    with st.expander(f"✅ Non-piracy — review ({len(nonpiracy)})"):
        if not nonpiracy:
            st.caption("Nothing marked non-piracy yet — those rows are kept here for "
                       "your review instead of being discarded.")
        else:
            copy_ui.copy_button(mon_links(nonpiracy),
                                label=f"📋 Copy non-piracy URLs ({len(nonpiracy)})")
            st.divider()
            for r in nonpiracy[:60]:
                mon_review_row(r)

    st.subheader("Export — every URL ever seen")
    all_rows = [{
        "platform": r["platform"], "id": r["id"], "title": r["title"],
        "channel": r["author"], "category": r["category"],
        "status": r["status"], "online": "yes" if r.get("online") else "no",
        "viewers": r["viewers"],
        "keywords": ", ".join(r["keywords"]),
        "first_seen": mon_iso(r["first_seen"]),
        "last_seen": mon_iso(r.get("last_seen")),
        "offline_reason": r.get("offline_reason", ""),
        "url": r["url"],
    } for r in sorted(records, key=lambda r: r["first_seen"], reverse=True)]
    table = pd.DataFrame(all_rows)
    e1, e2, e3 = st.columns(3)
    e1.download_button("⬇️ CSV (all records)", table.to_csv(index=False).encode("utf-8-sig"),
                       file_name="monitor_all.csv", mime="text/csv", width="stretch")
    e2.download_button("⬇️ JSON",
                       json.dumps(all_rows, ensure_ascii=False, indent=2),
                       file_name="monitor_all.json", mime="application/json",
                       width="stretch")
    e3.download_button("⬇️ URLs (.txt)",
                       "\n".join(f"{r['platform']}\t{r['url']}" for r in all_rows),
                       file_name="monitor_all_urls.txt", mime="text/plain",
                       width="stretch")
    st.caption(f"{len(records)} records persist in monitor_store.json — including "
               f"piracy, non-piracy and removed streams.")


module_now = st.sidebar.radio("Module", MODULES, key="module")
st.sidebar.selectbox(
    "Cards per load", PAGE_SIZES, index=PAGE_SIZES.index(CARDS_PER_PAGE),
    key=CARDS_KEY,
    help="How many more cards appear each time you scroll to the bottom "
         "(4-column grid, so rows × 4). 12–16 is a good balance; 20+ renders "
         "more slowly, especially on Streamlit Cloud.")
st.sidebar.toggle("Hover preview", value=True, key="hover_preview",
                  help="Play a muted live preview while the cursor rests on a "
                       "thumbnail (YouTube, Kick, Twitch).")
if module_now != MODULES[1] and monitor.running():
    mon_stat = monitor.status()
    st.sidebar.caption(f"📡 Monitoring runs in the background — sweep "
                       f"{mon_stat['runs']} at {mon_time(mon_stat.get('last_run'))}")
if module_now == MODULES[1]:
    monitor_page()
    st.stop()


st.title("🔴 Live Sports Search")
_names = " · ".join(f"**{PLATFORM_NAMES.get(p, p.title())}**"
                    for p in ["kick", "twitch", "youtube", "tiktok", "facebook"]
                    if p in LIVE_PLATFORMS)
st.caption(f"One keyword → {_names} — live streams only, with live badges, "
           "viewer counts, uptime, inline players and export. "
           "**TikTok and Facebook are in beta** — their results may be partial "
           "or delayed.")

with st.sidebar:
    st.header("Search")
    keyword = st.text_input("Keyword", value="football",
                            help="Team, league, game or event — e.g. football, NBA, "
                                 "champions league, uefa")
    selected = st.multiselect("Live platforms", list(LIVE_PLATFORMS), default=DEFAULTS,
                              format_func=pname)
    betas = [p for p in ("tiktok", "facebook") if p in LIVE_PLATFORMS]
    if betas:
        names = " and ".join(PLATFORM_NAMES[p] for p in betas)
        reasons = []
        if "tiktok" in betas:
            reasons.append("TikTok needs an out-of-India VPN exit (tiktok.com is "
                           "blocked in India), so it often returns nothing or times out")
        if "facebook" in betas:
            reasons.append("Facebook needs the local logged-in browser profile and "
                           "lists recent videos, not currently-live broadcasts")
        verb = "is" if len(betas) == 1 else "are"
        st.caption(f"⚠ {names} {verb} in beta — work in progress. "
                   + "; ".join(reasons) + ".")

    st.markdown("**Filters** — applied to every live row")
    st.number_input("Minimum viewers", min_value=0, value=0, step=10,
                    key="q_viewers", help="0 = no minimum")
    st.selectbox("Stream age", list(AGE_WINDOWS), key="q_age",
                 help="How long ago the stream started")
    st.text_input("Category contains", key="q_category",
                  placeholder="e.g. football, sports")
    st.selectbox("Sort by", list(SORTS), key="q_sort")
    st.caption("Live search only. Kick's public search returns at most 10 live "
               "streams per word, so its live channels are resolved individually; "
               "Twitch expands the matched categories and keeps their top streams. "
               "YouTube follows every live result page (up to ~100) and ranks "
               "keyword hits first without discarding the rest. TikTok uses its "
               "signed web search through a local signer, so it needs a working "
               "VPN/proxy exit (tiktok.com is blocked in India). Filters and "
               "sort run client-side, so they are exact.")

    limit = st.slider("Results per platform", 10, 200, 100, step=10)
    run = st.button("🔍 Search live", type="primary", width="stretch",
                    on_click=prepare_new_search)

    if "ldf" in st.session_state:
        st.divider()
        st.header("Loaded results")
        df_all = st.session_state["ldf"]
        present = sorted(df_all["platform"].unique().tolist())
        st.session_state.setdefault(platforms_key(), present)
        st.multiselect("Show platforms", present, format_func=pname,
                       key=platforms_key(),
                       help="Only filters the rows already loaded — it does not search again.")
        st.text_input("Search in results", key=query_key(),
                      placeholder="title, channel or category")
        st.button("♻ Clear result filters", on_click=clear_result_filters, width="stretch")

        st.divider()
        st.radio("View", ["🖼 Gallery", "📋 Table"], key="view", horizontal=True)

if run:
    if not keyword.strip():
        st.warning("Enter a keyword")
    elif not selected:
        st.warning("Pick at least one platform")
    else:
        perform_search(keyword.strip(), limit, selected, current_filters())

if "ldf" in st.session_state:
    df_all = st.session_state["ldf"]
    kw = st.session_state.get("lkw", "results")
    applied = st.session_state.get("lapplied") or LiveFilters()

    head, refresh = st.columns([4, 1], vertical_alignment="center")
    head.subheader(f"🔴 Live now for “{kw}”")
    if refresh.button("🔄 Refresh live", width="stretch",
                      help="Run the same search again — live results change fast"):
        perform_search(st.session_state.get("lkw", kw),
                       st.session_state.get("llimit", 60),
                       st.session_state.get("lsel", DEFAULTS),
                       st.session_state.get("lapplied", applied))

    selected_platforms = st.session_state.get(platforms_key())
    if selected_platforms is None:
        selected_platforms = df_all["platform"].unique().tolist()
    selected_platforms = to_slugs(selected_platforms)

    view_df = order_frame(
        refine(df_all, selected_platforms, st.session_state.get(query_key(), "")),
        applied.sort,
    )

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Live streams", len(df_all))
    m2.metric("Showing", len(view_df))
    m3.metric("Viewers (shown)", fmt_viewers(int(view_df["viewers"].sum())))
    m4.metric("Categories", view_df["category"].replace("", pd.NA).nunique())

    counts = " · ".join(f"{pname(p)} {n}" for p, n in
                        df_all["platform"].value_counts().items())
    st.caption(f"**{len(view_df)}** of {len(df_all)} live streams — {counts}")

    if applied.describe():
        st.caption(f"🔎 searched with: {applied.describe()}")
    if current_filters() != applied:
        st.info("Filters changed — press **🔍 Search live** to run them against the "
                "platforms again.")

    if st.session_state.get("lerrors"):
        st.caption("⚠️ skipped: " + ", ".join(
            f"{pname(k)} ({v})" for k, v in st.session_state["lerrors"].items()))

    player_panel(df_all)
    st.divider()

    view_links = [{"url": r["url"], "title": r["title"],
                   "platform": r["platform_name"]}
                  for r in view_df.to_dict("records")]

    if not selected_platforms:
        st.info("No platform selected in **Show platforms** (loaded results only).")
    elif not len(view_df):
        st.info("No loaded streams match — clear the result filters or search again "
                "with different filters.")
    else:
        t1, t2, t3 = st.columns([1.4, 1.4, 3], vertical_alignment="center")
        with t1:
            copy_ui.copy_button(view_links, label=f"📋 Copy all links ({len(view_links)})")
        with t2:
            copy_ui.open_button(view_links, label=f"↗ Open all ({len(view_links)})")
        with t3:
            st.caption("Copy gives one URL per line. More than 6 links open in a "
                       "single link-sheet tab, because browsers block the rest.")

        if st.session_state.get("view", "🖼 Gallery").startswith("🖼"):
            gallery(view_df)
        else:
            shown = view_df.reset_index(drop=True)
            event = st.dataframe(
                shown[["platform_name", "live", "title", "author", "viewers",
                       "category", "language", "uptime", "url"]],
                width="stretch", height=520, hide_index=True,
                on_select="rerun", selection_mode="multi-row", key="pick",
                column_config={
                    "platform_name": st.column_config.TextColumn("Platform", width="small"),
                    "live": st.column_config.TextColumn("Status", width="small"),
                    "title": st.column_config.TextColumn("Title", width="large"),
                    "author": st.column_config.TextColumn("Channel", width="medium"),
                    "viewers": st.column_config.NumberColumn("Viewers", format="%d"),
                    "category": st.column_config.TextColumn("Category", width="medium"),
                    "language": st.column_config.TextColumn("Lang", width="small"),
                    "uptime": st.column_config.TextColumn("Live for", width="small"),
                    "url": st.column_config.LinkColumn("URL", width="medium"),
                },
            )
            picked_rows = [i for i in (getattr(event.selection, "rows", None) or [])
                           if 0 <= i < len(shown)]
            if picked_rows:
                picked = shown.iloc[picked_rows].to_dict("records")
                s1, s2, s3 = st.columns([1.4, 1.4, 3], vertical_alignment="center")
                with s1:
                    copy_ui.copy_button(
                        picked, label=f"📋 Copy selected ({len(picked)})")
                with s2:
                    copy_ui.open_button(
                        picked, label=f"↗ Open selected ({len(picked)})")
                with s3:
                    st.caption("Selected rows only — tick rows in the table to change.")
            else:
                st.caption("Tip: select rows in the table to copy or open just those.")

    st.subheader("Export")
    export = view_df[["platform_name", "title", "author", "viewers", "category",
                      "language", "started", "uptime", "url"]].rename(
        columns={"platform_name": "platform", "author": "channel"})
    e1, e2, e3 = st.columns(3)
    e1.download_button("⬇️ CSV", export.to_csv(index=False).encode("utf-8-sig"),
                       file_name=f"{kw}_live.csv", mime="text/csv", width="stretch")
    e2.download_button("⬇️ JSON",
                       json.dumps(export.to_dict("records"), ensure_ascii=False,
                                  indent=2, default=str),
                       file_name=f"{kw}_live.json", mime="application/json",
                       width="stretch")
    e3.download_button(
        "⬇️ URLs (.txt)",
        "\n".join(f"{r['platform_name']}\t{r['url']}" for _, r in view_df.iterrows()),
        file_name=f"{kw}_live_urls.txt", mime="text/plain", width="stretch",
    )
else:
    st.info("Enter a keyword (team, league or event), pick platforms and filters, "
            "then hit **🔍 Search live**. Results are live streams only.")
