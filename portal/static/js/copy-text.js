/**
 * Copy text to the clipboard, falling back to a hidden textarea + execCommand('copy').
 *
 * navigator.clipboard is undefined outside secure contexts (plain http on a LAN host),
 * and it can exist but still reject (e.g. a permissions-policy block). Both cases fall
 * through to the execCommand path. Resolves to true when the text was copied and to
 * false otherwise; it never rejects.
 */
export async function copyText(text, { doc = document, nav = navigator } = {}) {
  if (nav.clipboard) {
    try {
      await nav.clipboard.writeText(text)
      return true
    } catch (error) {
      console.error('navigator.clipboard.writeText rejected, trying execCommand fallback', error)
    }
  }
  const previouslyFocused = doc.activeElement
  const textarea = doc.createElement('textarea')
  textarea.value = text
  textarea.style.position = 'fixed'
  textarea.style.opacity = '0'
  doc.body.appendChild(textarea)
  let copied = false
  try {
    textarea.focus()
    textarea.select()
    copied = doc.execCommand('copy')
  } catch (error) {
    console.error('execCommand copy threw', error)
    copied = false
  } finally {
    textarea.remove()
    // Give focus back to the control the user was on (e.g. the Copy button).
    if (previouslyFocused && typeof previouslyFocused.focus === 'function') {
      previouslyFocused.focus()
    }
  }
  return Boolean(copied)
}

// The latest copy attempt per button. Only that attempt may update the label, and
// its reset timer is the only one kept alive.
const latestAttempt = new WeakMap()

/**
 * Copy text and show the result on a button: 'Copied!' or 'Copy failed', then
 * back to 'Copy' after resetDelay ms. A newer click cancels the pending reset and
 * supersedes any earlier attempt still in flight, so a stale completion cannot
 * overwrite the feedback for the latest click.
 */
export async function copyWithButtonFeedback(button, text, { resetDelay = 2000, ...options } = {}) {
  clearTimeout(latestAttempt.get(button)?.timer)
  const attempt = { timer: null }
  latestAttempt.set(button, attempt)
  const copied = await copyText(text, options)
  if (latestAttempt.get(button) !== attempt) return copied
  button.textContent = copied ? 'Copied!' : 'Copy failed'
  attempt.timer = setTimeout(() => {
    button.textContent = 'Copy'
  }, resetDelay)
  return copied
}
