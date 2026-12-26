"""core/connect_page.py —— 连接外部账号的那一页(GitHub / Slack / Notion / Discord / Google)。

模型用到一个还没连接账号的节点时,把这一页的网址给人(``core/node_tools.py``)。页面只有两件事:贴一个令牌,
或者填自建应用的编号再去网页登录。所有插进 HTML 的值一律转义。
"""

from __future__ import annotations

from html import escape
from typing import Any, Dict

from core import oauth_connectors as oc

_STYLE = (
    "<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width'><style>"
    "body{font:15px/1.7 system-ui;background:#11131c;color:#eaf6ff;display:grid;place-items:center;min-height:100vh;"
    "margin:0}main{width:min(30rem,90vw)}h2{font-weight:600}form{margin:1.6rem 0}label{display:block;opacity:.75}"
    "input{width:100%;box-sizing:border-box;padding:.6rem .7rem;margin:.3rem 0 .9rem;border-radius:.5rem;"
    "border:1px solid #39405a;background:#191c29;color:inherit;font:inherit}button{padding:.55rem 1.3rem;border:0;"
    "border-radius:.5rem;background:#5b8cff;color:#fff;font:inherit;cursor:pointer}a{color:#9dbcff}"
    ".bad{color:#ffb3a8}pre{background:#191c29;padding:.8rem;border-radius:.5rem;white-space:pre-wrap;"
    "word-break:break-all;user-select:all}small{opacity:.7}code{word-break:break-all}</style><body><main>"
)


def page(body: str) -> str:
    return _STYLE + body


def connect_page(service: str, ticket: str, problem: str = "") -> str:
    meta = oc.CONNECTORS.get(service)
    if not meta or not oc.ticket_ok(service, ticket):
        return _STYLE + "<h2>这个网址已经失效</h2><p>回去再说一次要做的事,会给你一个新的。</p>"
    label = escape(str(meta["label"]))
    app = f"<a href='{escape(meta['create_app_url'])}' target='_blank' rel='noreferrer'>{label} 的开发者页面</a>"
    hidden = f"<input type='hidden' name='ticket' value='{escape(ticket)}'>"
    out = [_STYLE, f"<h2>连接 {label}</h2>"]
    if problem:
        out.append(f"<p class='bad'>{escape(problem)}</p>")
    if service in oc.TOKEN_ENV:
        out.append(
            f"<form method='post'>{hidden}<label>贴一个访问令牌<input type='password' name='token' required "
            f"autocomplete='off'></label><button>连接</button></form>"
        )
    if meta.get("authorize_url"):
        ready = oc.has_app(service)
        fields = (
            ""
            if ready
            else (
                f"<p><small>要先在{app}建一个应用(只建一次):{escape(meta['create_hint'])}<br>redirect_uri:"
                f"<code>{escape(oc.redirect_uri(service))}</code></small></p>"
                "<label>Client ID<input name='client_id' required autocomplete='off'></label>"
                "<label>Client Secret<input type='password' name='client_secret' required autocomplete='off'></label>"
            )
        )
        out.append(f"<form method='post'>{hidden}{fields}<button>去网页登录</button></form>")
    else:
        out.append(f"<p><small>令牌在{app}里拿:{escape(meta['create_hint'])}</small></p>")
    return "".join(out)


def connected_page(service: str, res: Dict[str, Any]) -> str:
    name = escape(str(oc.CONNECTORS.get(service, {}).get("label", service)))
    if not res.get("ok"):
        return f"{_STYLE}<h2>没有连上 {name}</h2><p class='bad'>{escape(str(res.get('error') or ''))}</p>"
    account = f"({escape(str(res['account']))})" if res.get("account") else ""
    return (
        f"{_STYLE}<h2>{name} 已连接{account}</h2><p>可以关掉这一页,回去继续。</p>"
        "<script>setTimeout(()=>window.close(),3000)</script>"
    )


__all__ = ["connect_page", "connected_page", "page"]
