"""Public, data-free entry point for STAY Family Universal Links."""

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

router = APIRouter(include_in_schema=False)
JOIN_PATH = "/family/join"
ROOM_PATH = "/family/room"
APP_ID = "BJ74JQ9L82.com.obernburg2025.RemembermeAI"
APP_STORE_URL = "https://apps.apple.com/app/id6780634832"


@router.get("/.well-known/apple-app-site-association")
def apple_app_site_association():
    return JSONResponse(
        {"applinks": {"details": [{"appIDs": [APP_ID], "components": [{"/": JOIN_PATH}, {"/": ROOM_PATH}]}]}},
        headers={"Cache-Control": "public, max-age=3600"},
    )


COPY = {
    "en": (
        "Family invitation", "You’ve been invited to join a family on STAY.",
        "Install STAY, then tap the original invitation again.",
        "Get STAY", "Copy invitation link", "Invitation copied",
        "Copied the invitation. You can paste it in STAY under Family → Use an invitation.",
        "This invitation link is incomplete.",
        "Open the original message or ask the sender for a new link.",
    ),
    "de": (
        "Familieneinladung", "Du wurdest in eine Familie auf STAY eingeladen.",
        "Installiere STAY und tippe danach erneut auf die ursprüngliche Einladung.",
        "STAY laden", "Einladungslink kopieren", "Einladung kopiert",
        "Einladung kopiert. Du kannst sie in STAY unter Familie → Einladung einlösen einfügen.",
        "Dieser Einladungslink ist unvollständig.",
        "Öffne die ursprüngliche Nachricht oder bitte um einen neuen Link.",
    ),
}
ROOM_COPY = {
    "en": ("Shared memory space", "Open your shared space in STAY.",
           "Install STAY, then scan the original QR code or open this link again."),
    "de": ("Geteilter Erinnerungsraum", "Öffne deinen geteilten Raum in STAY.",
           "Installiere STAY und scanne den ursprünglichen QR-Code erneut oder öffne diesen Link noch einmal."),
}


def browser_language(value: str) -> str:
    supported = []
    for entry in value.split(","):
        locale, _, weight = entry.partition(";")
        language = locale.strip().lower().partition("-")[0]
        if language not in COPY:
            continue
        try:
            priority = float(weight.strip()[2:]) if weight.strip().startswith("q=") else 1.0
        except ValueError:
            continue
        if 0 < priority <= 1:
            supported.append((priority, language))
    return max(supported, key=lambda match: match[0])[1] if supported else "en"


@router.get(JOIN_PATH, response_class=HTMLResponse)
@router.get(ROOM_PATH, response_class=HTMLResponse)
def family_invitation_page(request: Request):
    language = browser_language(request.headers.get("Accept-Language", ""))
    title, heading, instructions, get_app, copy_button, copied, status, invalid, recover = COPY[language]
    is_room = request.url.path == ROOM_PATH
    if is_room:
        title, heading, instructions = ROOM_COPY[language]
    return HTMLResponse(f"""<!doctype html>
<html lang="{language}">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>{title} · STAY</title>
<style>
* {{ box-sizing: border-box }}
body {{ margin: 0; min-height: 100svh; display: grid; align-items: center;
  background: #191619; color: #fff8f8; font: 1rem/1.5 system-ui, sans-serif }}
main {{ max-width: 32rem; margin-inline: auto; padding: 2rem 1.5rem }}
.brand {{ font-weight: 750; color: #ffb1ad }}
h1 {{ font: 700 2rem/1.15 system-ui, sans-serif }}
p {{ color: #e4dbe1 }}
a, button {{ display: flex; justify-content: center; align-items: center; border: 0;
  min-height: 48px; padding: .65rem 1.1rem; border-radius: .5rem; font: inherit;
  font-weight: 700; text-align: center }}
a {{ color: #261318; background: #ffb1ad; text-decoration: none }}
button {{ margin-top: .75rem; background: transparent; color: #fff8f8; width: 100%; cursor: pointer }}
[hidden] {{ display: none }}
input {{ width: 100%; padding: .5rem; font: inherit }}
:focus-visible {{ outline: 2px solid #fff; outline-offset: 3px }}
</style>
<script src="/family/invitation.js" defer></script>
<main>
  <div class="brand">STAY</div>
  <h1 id="heading" data-invalid="{invalid}">{heading}</h1>
  <p id="instructions" data-invalid="{recover}">{instructions}</p>
  <a href="{APP_STORE_URL}" id="install">{get_app}</a>
  <button type="button" id="copy" data-enabled="{str(not is_room).lower()}" data-copied="{copied}" hidden>{copy_button}</button>
  <input id="link" aria-label="{copy_button}" readonly hidden>
  <p role="status" id="status" data-copied="{status}"></p>
</main>
</html>""", headers={
        "Cache-Control": "no-store",
        "Vary": "Accept-Language",
        "Content-Language": language,
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    })


@router.get("/family/invitation.js")
def invitation_script():
    # The token stays in the URL fragment: preview bots and the web server never get it.
    return Response("""const token = location.hash.slice(1);
const copy = document.getElementById('copy');
const input = document.getElementById('link');
const status = document.getElementById('status');
if (/^[A-Za-z0-9_-]{43}$/.test(token)) {
  if (copy.dataset.enabled === 'true') {
    const link = location.origin + location.pathname + '#' + token;
    copy.hidden = false;
    copy.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(link);
        copy.textContent = copy.dataset.copied;
        status.textContent = status.dataset.copied;
      } catch {
        input.hidden = false;
        input.value = link;
        input.focus();
        input.select();
      }
    });
  }
} else {
  for (const id of ['heading', 'instructions']) {
    const element = document.getElementById(id);
    element.textContent = element.dataset.invalid;
  }
  document.getElementById('install').hidden = true;
}
""", media_type="application/javascript", headers={
        "Cache-Control": "public, max-age=3600",
        "X-Content-Type-Options": "nosniff",
    })
