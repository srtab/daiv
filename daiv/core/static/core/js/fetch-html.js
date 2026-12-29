/**
 * `fetchHtml(url, options)`: the document `url` answers with, or null when it fails or can't be reached. Whoever is
 * signed out is sent to the sign-in page, which is no answer.
 */
window.fetchHtml = async (url, options) => {
  try {
    const response = await fetch(url, options);
    if (!response.ok || response.redirected) return null;
    return new DOMParser().parseFromString(await response.text(), "text/html");
  } catch {
    return null;
  }
};
