# Clipboard Copy Fix

## Summary
Fixes copy buttons for rendered code blocks and message-level copy actions when Clankr is served from an ordinary HTTP local-network origin (for example, `http://helicon/`).

## Root cause
The code-block button called `navigator.clipboard.writeText()` directly. Browsers generally expose the modern Clipboard API only in secure contexts, so ordinary HTTP hostnames may not have access to it. The code-block handler also had no rejection handler, making failures appear silent.

## Implementation
- Add one shared `writeClipboardText()` helper.
- Prefer the modern Clipboard API in secure contexts.
- Fall back to a temporary, off-screen textarea and `document.execCommand('copy')` when the modern API is unavailable or rejects.
- Route both code-block and message-level copy actions through the helper.
- Show a visible failure state if neither method succeeds.

## Verification
Manual browser checks are required because the repository does not currently have a JavaScript/browser test harness:
1. Serve Clankr at its normal local HTTP hostname (not just `localhost`).
2. Ask the assistant to return fenced code in at least two languages, including LaTeX.
3. Click each code block's **copy** button and paste into a plain-text editor.
4. Check that indentation, line breaks, backslashes, and special characters are preserved.
5. Check message-level **Copy** still works.
6. Repeat on a secure origin to exercise the modern Clipboard API path.

No backend or database changes are involved.
