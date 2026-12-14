Depends: none
Locks: shared
Verify: tests/test_polish_reader_errors.py
Requires: tests/test_polish_reader_errors.py

# 02 Reader part-size 404, finished progress, end of book, JSON error pages, error back links

Roadmap items P1-P5 in docs/ROADMAP.md ("Polish review"). Read them first. Work in app/main.py, app/templates/read.html, app/templates/error.html (and app/errors.py only if needed). Look at tests/test_reader*.py and an existing test using a shelved EPUB fixture to build tests.

1. P1: in the read route, when the requested `part` exceeds the number of parts for the chapter, answer a 303 redirect to the last existing part of that chapter instead of the 404 "That part does not exist". Part < 1 or a chapter that does not exist keeps its current behaviour. Test: open part 5 of a chapter that has 5 parts, change to a size giving fewer parts, request part 5 again -> 303 to the last part.
2. P2: when the page being served has no next page (`next_url is None`), record progress as 100 percent. Test: reading the last part of the last chapter of a book with more than one block in that part gives 100 in the saved reading state / home "Currently Reading" percent.
3. P3: on the last part (no next_url) show `<p class="readpos">The End</p>` and a link "Contents" to the contents page. Test on the served HTML.
4. P4: register exception handlers so Starlette HTTPException (404, 405, ...) and RequestValidationError (422) render the normal HTML error page via `_error_response` with the same status code, not JSON. Keep existing RetroShelfError handler. Routes that deliberately return plain text (e.g. /health) or custom responses must be unchanged. Tests: `/nope` is 404 text/html containing the main-menu link; `/read/x/abc/1` is a 4xx HTML page; POST to a GET-only route is 405 HTML.
5. P5: `_error_response` and error.html get an optional `back_url`; render a second link "Back to the book" when given. Pass `/book/{bid}` from the reader routes' error path. The reader error text must suggest "Open in iBooks" only when the book is an EPUB; for other formats (CBZ) say it cannot be opened in the reader and omit the iBooks advice. Tests for both.

Allowed files: app/main.py, app/errors.py, app/templates/read.html, app/templates/error.html, tests/test_polish_reader_errors.py (new). Do not touch app/static or other templates. Each test must fail on the old code. Zero JavaScript, no modern CSS.
