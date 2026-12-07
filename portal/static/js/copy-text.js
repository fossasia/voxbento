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
  }
  return Boolean(copied)
}

const resetTimers = new WeakMap()

/**
 * Copy text and show the result on a button: 'Copied!' or 'Copy failed', then
 * back to 'Copy' after resetDelay ms. A rapid second click cancels the earlier reset.
 */
export async function copyWithButtonFeedback(button, text, { resetDelay = 2000, ...options } = {}) {
  const copied = await copyText(text, options)
  clearTimeout(resetTimers.get(button))
  button.textContent = copied ? 'Copied!' : 'Copy failed'
  resetTimers.set(button, setTimeout(() => {
    button.textContent = 'Copy'
    resetTimers.delete(button)
  }, resetDelay))
  return copied
}
