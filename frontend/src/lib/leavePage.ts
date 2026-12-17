/**
 * Leave the SPA for `url` with a full-page navigation: an OAuth start, a
 * `slack://` deep link, a site or local runner handing the browser back.
 *
 * Every such navigation goes through here, so a test watches this function
 * (`vi.mock('@/lib/leavePage')`) instead of stubbing `window.location`, which
 * is unforgeable in a real browser window and in the tests' DOM.
 */
export function leavePage(url: string): void {
  window.location.assign(url)
}
