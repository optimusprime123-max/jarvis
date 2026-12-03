---
name: desktop-operator
description: Operate visible Windows applications through UI Automation and verify the result after each meaningful transition.
---

# Visible desktop workflow

1. Use `desktop.list_windows` to see what is already open. Target windows with the exact `hwnd` returned by the matching list result; titles can be shared or change after an action. Use title matching only as a fallback. For a browser, use `browser.observe` to get its accessible controls and redacted URL; for another app, use `desktop.observe_window`. Both skip screenshots by default. Set `include_screenshot` to `true` only when visual context is needed and the mission's desktop-sharing policy permits it.
2. Match controls by their visible name and use `desktop.click_control` when exactly one enabled control matches. Inspect field names and automation IDs before changing text, checkboxes, or dropdowns. If UI Automation misses important visual state, request the optional screenshot; use coordinates only when accessibility controls do not expose the target.
3. Use `browser.select_tab` with an exact visible tab name to switch tabs; use `browser.navigate` to replace the selected tab's page or `browser.open_in_new_tab` to preserve it. Each action requires approval. The selection tool reports if UI Automation could verify the tab state. Observe the page again after either transition.
4. After a click or navigation, use `desktop.wait_for_control` to check an exact expected control's visibility or absence, then inspect the window again before continuing. Only treat a transition as verified when the wait result says `verified: true`. On timeout or incomplete UI Automation, re-observe or stop; do not replay a stale action sequence.
5. Use `desktop.set_text_field` for one exact visible non-password field; it verifies the value and asks for approval. Use `desktop.set_form_control` to set one exact checkbox or dropdown option; it verifies the requested state and asks for approval. Use `desktop.type_text` only when UIA does not expose the field and focus has been checked. Use `desktop.press_keys` for simple named keys and shortcuts.
6. Review the approval prompt and its exact action before proceeding. Stop for confirmation before sending, buying, publishing, deleting, submitting, or changing account/security settings.
7. Report what the UI showed after the action. Do not claim success based only on a click being issued.

Keep control visible and ordinary. Never attempt stealth, human impersonation, bot-detection evasion, or CAPTCHA bypass.
