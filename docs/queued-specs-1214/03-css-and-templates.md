Depends: 02
Locks: shared
Verify: tests/test_polish_css_templates.py tests/test_old_ipad_guard.py
Requires: tests/test_polish_css_templates.py

# 03 CSS, template accessibility and cache-busting polish

Roadmap items P6-P10, P13-P15 ("Polish review" in docs/ROADMAP.md). Read them first. HARD RULE: iOS 5.1.1-12 Safari, no JavaScript, no flex/grid/var()/calc()/rem/vh/vw/sticky/:not/transforms; tests/test_old_ipad_guard.py must keep passing.

- P6: remove the hardcoded `Lib:online` token from app/templates/base.html footer (leave the rest of the footer).
- P7: in app/static/app.css make links inside `.readpage` use the sepia reader link colour in every colour theme (the rules `body.color-green a` and `body.color-white a` currently win). Keep the phosphor reader theme as it is. Test: assert via the CSS text that a `.readpage a` rule exists with specificity at least that of the theme rules for green and white (e.g. `body.color-green .readpage a`).
- P8: give `.readsplit a, .readtheme a, .readsize a, .readlead a, .readfont a, .readalign a, .readmarg a` (check exact class names in read.html) one shared rule `display:inline-block; padding:11px 8px;`, and mark the currently selected choice with class `on` in read.html (derive from the cookies/values the route already passes; if the template lacks the current value, say so in your report and leave the marker out) styled bold/underlined. Contents entries in toc.html become class `navlink` links like elsewhere.
- P9: every `/prefs` link in base.html and read.html that passes `next={{ request.url.path }}` must pass path plus query string instead, URL-encoded (Jinja `urlencode`; look at how it is built today). Test: render `/search?q=abc` and check the prefs links' next value contains `q%3Dabc` (or the encoding the code uses) and that following the prefs link redirects back with the query.
- P10: add `word-wrap:break-word;` to `.wrap` and `.readpage pre {white-space:pre-wrap; word-wrap:break-word;}` in app.css.
- P13: base.html links the stylesheet as `/static/app.css?v=<token>` where the token is a short sha1 hex of app.css contents computed once at import in app/render.py and exposed as a Jinja global `css_version`. Test: the served page contains `app.css?v=` followed by 8+ hex chars equal to the hash of the file; `/static/app.css?v=x` still serves.
- P14: change the top-of-page `<div class="sectionhead">` in the page templates (toc, list, feed, shelves, shelf, bookmarks, status, find, admin, account, profiles, login, setup) to `<h1 class="sectionhead">`, and make read.html's heading level h1-before-h2 sensible (first heading on the page is an h1, e.g. change its `<h2>` to `<h1>` if it is the page title). Check app.css so `h1.sectionhead` renders like `.sectionhead` did (margins reset, same size); adjust CSS minimally. Test: each of those pages served in tests has exactly one h1.
- P15: add `aria-label="New name for {{ p.name }}"` to the rename-profile input in account.html.

Allowed files: app/static/app.css, app/render.py, app/templates/*.html EXCEPT that app/templates/read.html and app/templates/error.html are also edited by spec 02 (this spec runs after it, never in parallel: Locks), tests/test_polish_css_templates.py (new). Do not edit app/main.py. Existing tests that assert old markup (e.g. sectionhead divs, Lib:online) may be updated only to the new markup; never weakened.
