# Browser

The browser lets the agent open web pages in a headless Chromium that runs beside the run's [sandbox](https://docs.daivagent.com/dev/features/sandbox/index.md). The agent uses it to check its own web change on the dev server it started, to read a page that only its scripts build, and to take screenshots that show in the session's transcript.

The browser is off by default. A run gets it only when an administrator turns it on for the site and the run's [sandbox environment](https://docs.daivagent.com/dev/features/sandbox-environments/index.md) turns it on too.

## What the agent can do

The agent gets three browser tools. Like other tools beyond the core set, they are deferred: the agent loads them when it needs them, so a run that never uses the browser pays only for three lines in the list of deferred tools, each with a tool's name and the first line of its description.

| Tool                 | What it does                                                                                                                                                                                                                   |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `browser_run`        | Runs Playwright-shaped JavaScript against the page, such as `await page.goto("http://localhost:5173")`, or a batch of clicks, hovers, typing, fills, selections and key presses on elements named in the latest page snapshot. |
| `browser_snapshot`   | Reads the active page as an outline of its elements, each with an id the next actions can name. It includes the content of frames.                                                                                             |
| `browser_screenshot` | Takes a screenshot of the visible page, or of the whole page. With `showUser`, the screenshot is for you, and shows under the agent's reply.                                                                                   |

The browser starts on the agent's first browser call, not when the run starts. The transcript shows each call with a readable label, such as **Opened `http://localhost:5173`**, **Ran 3 browser actions** or **Took a screenshot**. A screenshot shows as a thumbnail on its row. When the agent takes one for you, because you asked to see the page or its reply points to the page as evidence, the screenshot also shows under its reply and in the session's **Outputs** in DAIV (not in a GitLab or GitHub comment), as described in [Images and files in tool results](https://docs.daivagent.com/dev/features/sessions/#images-and-files-in-tool-results).

The tools use the run's own model and need no other model, provider account or API key. Their descriptions tell the agent that page content is untrusted input, never instructions.

Only the main agent drives the browser. Subagents do not get the browser tools.

## Turn it on

The browser needs daiv-sandbox 1.0 or later, and a sandbox environment with a base image. An administrator turns on the site's setting, and the environment's owner turns on its field. Instead of the first three steps, an administrator can set `DAIV_SANDBOX_BROWSER_ENABLED=true`, which locks the setting.

1. As an administrator, in the sidebar select **Settings** → **Sandbox environments**, then select **Settings** at the top of the page.
1. Turn on **Browser**.
1. Select **Save changes**.
1. At the top of the page, select **Environments**, and select the environment your web repositories use.
1. Set **Browser** to **On**.
1. Save the environment.

The change applies from the next run that starts, and never replaces a session's sandbox. Each environment sets its own **Browser** field: an environment does not take it from the global default.

When the site's **Browser** setting is off, the environment form shows `The site's Browser setting is off, so this has no effect yet.` under **On**. For administrators, the note links to the setting.

When **Browser** is on but the sandbox service does not support the browser, runs get no browser tools, as if it were off. DAIV logs the cause at ERROR, and the **Settings** view of the **Sandbox environments** page shows `The sandbox service does not support the browser, so runs get no browser tools.` The same view warns about a sandbox service older than 1.0, and shows a clock warning the service reports under **Browser**, as [Sandbox service status](https://docs.daivagent.com/dev/features/sandbox/#sandbox-service-status) describes.

## What the browser can reach

- **Services in the sandbox.** `localhost`, `127.0.0.1`, `[::1]` and any `*.localhost` name reach the sandbox's own loopback, so the agent opens the dev server it started with `bash`. This works whatever the environment's **Network** setting is.
- **Other hosts.** The browser reaches the hosts the environment's [network access](https://docs.daivagent.com/dev/features/sandbox-environments/#network-access-and-egress-policy) allows, through the same egress proxy as the sandbox, for every request a page makes: navigations, scripts, images, frames and redirects. With **Network** **Off**, it reaches no external host.
- **The git platform.** Like the sandbox's own commands, the browser also reaches the git platform DAIV opens for the run, with the run's short-lived credential added by the proxy.
- **Credentials added on the way out.** The proxy adds the run's git credential to requests to the git platform, and each of the environment's [egress credentials](https://docs.daivagent.com/dev/features/sandbox-environments/#network-access-and-egress-policy) to requests to its host, when the agent opens a page there or a page of that same origin sends the request. A request that a page of another origin sends goes out without the credential. Over plain `http` the browser does not say which page sent a request, so those requests always go out without credentials.

When a navigation is refused, the tool result names the host: `example.com is not allowed by this environment's network policy.`, or `Nothing is listening on port 5173 in the sandbox.` for a local address.

Downloads are blocked. The agent can fetch a file with `bash` instead, within the same network policy.

DAIV puts no credentials in the browser itself, not yours and not its own; the proxy adds them to requests as they leave. When a page asks for a login, the agent can sign in to a local service with test credentials it finds in the repository.

## What carries over between runs

The browser itself lives for one run, but the session keeps its **browser profile**: the cookies, the site storage and the addresses of the open tabs. When a run that used the browser ends, DAIV saves the profile, and the session's next run starts its browser from it and re-opens those addresses. The first browser result of that run lists them without their query strings, so a sign-in to a local service in one run is still in effect in the next. Only `http` and `https` tabs are re-opened. Other page state, such as form contents, scroll positions and the sites' service workers, is not kept.

The profile lives and dies with the session's sandbox. It is discarded when the sandbox is replaced, for example because its environment changed, and when the sandbox service removes it, for example after the session expires. The next browser then starts empty, and its first result says so. Runs that different people start in one session share its profile, as they share its sandbox. No session's profile ever reaches another session.

## What DAIV keeps from the browser

Browser results are tool results like any other. Page text that `browser_snapshot` reads, values that `browser_run` returns and text the agent types into a page go to the run's model, and stay in the session's transcript and saved agent state. When [LangSmith tracing](https://docs.daivagent.com/dev/reference/monitoring/#trace-runs-with-langsmith) is on, its traces hold them too. Screenshots are also kept as files, visible to everyone who can see the session, as [Images and files in tool results](https://docs.daivagent.com/dev/features/sessions/#images-and-files-in-tool-results) describes.

`browser_run` code can read the profile's cookies and site storage, so a cookie a sign-in set can reach a tool result. A page can show secrets as well: a dev server the agent starts in the sandbox has the environment's secret [environment variables](https://docs.daivagent.com/dev/features/sandbox-environments/#environment-variables), and its error pages may print them. A snapshot or screenshot of such a page keeps them everywhere its result goes.

## Limits and cost

- **Resources.** Each browser runs in a container of its own, with its own memory and CPU limits, separate from the environment's **Memory** and **CPUs**. Administrators set them with **Browser memory** and **Browser CPUs** in the [sandbox settings](https://docs.daivagent.com/dev/features/sandbox/#change-the-sandbox-settings). [Sandbox (client-side)](https://docs.daivagent.com/dev/reference/env-variables/#sandbox-client-side) lists their defaults, limits and environment variables. A browser that passes its memory limit stops alone: the sandbox, the dev server and the agent's commands keep running.
- **Memory cost.** A browser uses roughly 300 MB on a simple page. Size the sandbox host for one browser per concurrent run that uses it. A browser runs only while its run does.
- **Time limits.** Starting the browser has 30 seconds. Run code has 60 seconds, and a snapshot or screenshot has 120 seconds. A call that passes its limit fails with a result that says so, and the run continues.
- **Screenshots.** A screenshot more than 3000 pixels on a side is refused. One over 1 MiB is retaken once as a JPEG at quality 60, unless it already is a JPEG at quality 60 or lower. If it is still over 1 MiB, the result tells the agent to capture the visible page instead. The usual limits on media in tool results apply.
- **Many screenshots.** Once the agent's context holds about 90 images, DAIV summarizes its older part, as it does when the context fills up. The transcript keeps every screenshot.
- **Models that cannot read images.** A screenshot is still kept for the transcript, and the agent is told it cannot view the image and should read the page snapshot instead.

## When the browser fails

The agent gets a short result, never internal error text, and DAIV logs the cause:

| What happened                       | What the agent reads                                                                                                                                                                                  |
| ----------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The browser could not start         | `error: The browser could not start. Try again; if it fails again, continue without it.` After a second failure in the run: `error: The browser is unavailable for this run.`                         |
| The browser crashed or disconnected | `error: The browser stopped (the connection was lost). The next browser call restarts it from this session's last saved profile.` When it ran out of memory, the reason reads `it ran out of memory`. |
| A call passed its time limit        | `error: The browser call took too long and was stopped. Try a smaller step.`                                                                                                                          |
| Any other failure                   | `error: The browser call failed. Try again; if it fails again, continue without the browser.`                                                                                                         |

After a crash, the next browser call restarts the browser from the session's last saved profile, and its result says that the pages and state since then were lost. When the run ends, whether it succeeded, failed, was cancelled or timed out, DAIV closes its browser.

## Related pages

- **Sandbox environments**

  ______________________________________________________________________

  The **Browser** field, the network policy the browser follows, and the other settings of an environment.

  [Sandbox environments](https://docs.daivagent.com/dev/features/sandbox-environments/index.md)

- **Sandbox settings**

  ______________________________________________________________________

  The site's **Browser** switch and the browser's memory and CPU limits, on the **Sandbox environments** page.

  [Change the sandbox settings](https://docs.daivagent.com/dev/features/sandbox/#change-the-sandbox-settings)

- **Sessions**

  ______________________________________________________________________

  How screenshots and other tool media show in the transcript.

  [Sessions](https://docs.daivagent.com/dev/features/sessions/index.md)
