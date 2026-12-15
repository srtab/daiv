# Request Tracker triage

DAIV triages each new Request Tracker (RT) ticket as soon as it is created. The DAIV agent reads the ticket and classifies it as a bug, a configuration issue, a how-to question or unclear. When the ticket is code-related, the agent also runs a root-cause analysis against the queue's repository. DAIV posts the report on the ticket as an **internal comment**: staff-only, and not emailed to the requester.

The whole integration is a single RT scrip. It needs no bridge service, no webhook receiver and no polling.

## How it works

When a ticket is created, RT runs the scrip. The scrip looks up the queue's repository and submits a job to DAIV's jobs API. DAIV's agent then loads the ticket through the RT MCP server, triages it, and posts the report on the ticket through the same server.

```
RT ticket Create
      │
      ▼
RT scrip (Perl, "On Create", applies to allow-listed queues)
   1. Resolve queue → repo_id
   2. Build prompt (ticket id, url, queue, subject)
   3. POST $DAIV_URL/api/jobs
      │
      ▼
DAIV agent runs asynchronously
   - Reads the full ticket via its RT MCP tool
   - Does triage; if code-related, performs RCA against the repo
   - Posts the report as an internal comment on the ticket via RT MCP
```

The scrip is fire-and-forget. It submits the job with a 5-second socket timeout and a 10-second hard wall-clock ceiling (through `alarm`), and it traps any `die` from the HTTP client or the JSON parser in `eval`. A DAIV outage, including a DNS failure or a malformed response, never blocks or aborts the ticket-create transaction.

## Prerequisites

- A DAIV deployment that the RT host can reach, with the [jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md).
- A DAIV admin account: only admins manage [service accounts](https://docs.daivagent.com/dev/getting-started/accounts/#service-accounts).
- An RT MCP server that authenticates as an RT user with rights to **comment** on the target queues. A dedicated `daiv-bot` RT user keeps the comments clearly attributed. When the server runs on an internal network, an admin first opens that network to personal servers, as [Personal servers](https://docs.daivagent.com/dev/customization/mcp-tools/#personal-servers) describes.
- A model for RT's jobs: a default model on RT's service account, a system default model in DAIV, or an `agent_model` in the scrip's request. The scrip sends no `agent_model`, and DAIV refuses a job with `400` when no model is available (see [Error responses](https://docs.daivagent.com/dev/features/jobs-api/#error-responses)).

## Set up RT's service account

RT runs on a DAIV [service account](https://docs.daivagent.com/dev/getting-started/accounts/#service-accounts): the scrip submits its jobs with the service account's API key, so they keep working when the person who set them up leaves. RT's runs show under the service account's name, with its own rate limit, and load the RT MCP server as one of its personal servers rather than a global one, so no person's run can comment on tickets through it. When one of RT's runs asks a question or fails, the eligible people subscribed to its repository hear it, or every active admin when none is eligible, as [Service accounts](https://docs.daivagent.com/dev/getting-started/accounts/#service-accounts) describes.

DAIV shows an API key once

The key has the form `prefix.secret`. Store it when you create it: you cannot retrieve it later.

1. Under **Admin** → **Users**, create a service account for RT, for example named `RT`, as [Create a service account](https://docs.daivagent.com/dev/getting-started/accounts/#create-a-service-account) describes.
1. On its page, under **Repositories**, add every repository you map in `%QUEUE_REPO_MAP`, as [List a service account's repositories](https://docs.daivagent.com/dev/getting-started/accounts/#list-a-service-accounts-repositories) describes.
1. On each repository's row, subscribe the people who should answer RT's questions there, as [Subscribe people to a service account's repositories](https://docs.daivagent.com/dev/getting-started/accounts/#subscribe-people-to-a-service-accounts-repositories) describes.
1. On its page, under **MCP servers**, add the RT MCP server, as [Give a service account MCP servers](https://docs.daivagent.com/dev/getting-started/accounts/#give-a-service-account-mcp-servers) describes.
1. On its page, under **API keys**, create a key for the scrip and copy it, as [Create and revoke a service account's API keys](https://docs.daivagent.com/dev/getting-started/accounts/#create-and-revoke-a-service-accounts-api-keys) describes.
1. On its page, under **Model**, set RT's thinking level, for example `high`, and optionally its model, as [Set a service account's default model and thinking level](https://docs.daivagent.com/dev/getting-started/accounts/#set-a-service-accounts-default-model-and-thinking-level) describes. With no model set there, each repository's `.daiv.yml` model, then the system default, runs RT's tickets.

## Configure RT

### Add the DAIV endpoint and key to `RT_SiteConfig.pm`

1. Open `RT_SiteConfig.pm` on the RT host.

1. Add these lines:

   ```
   Set($DAIV_URL,     'https://daiv.example.com');
   Set($DAIV_API_KEY, 'prefix.secret');
   ```

1. Reload RT, for example with `apache2ctl graceful`, or whichever reload command your RT host uses.

Replace `https://daiv.example.com` with your DAIV base URL and `prefix.secret` with the API key.

### Install the scrip

1. In the RT web UI, open **Admin** → **Scrips** → **Create**.

1. Enter these values:

   | Field       | Value                                                                                    |
   | ----------- | ---------------------------------------------------------------------------------------- |
   | Description | `DAIV triage on create`                                                                  |
   | Condition   | `On Create`                                                                              |
   | Action      | `User Defined`                                                                           |
   | Template    | `Blank`                                                                                  |
   | Stage       | `TransactionCreate`                                                                      |
   | Applies To  | *(leave empty; you set it in [Attach the scrip to queues](#attach-the-scrip-to-queues))* |

1. In **Custom action preparation code**, enter `return 1;`.

1. In **Custom action cleanup code**, paste the body of [`rt-daiv-triage.scrip.pl`](https://docs.daivagent.com/dev/integrations/rt/rt-daiv-triage.scrip.pl). Cleanup runs after RT commits the ticket transaction, so the agent can load the new ticket through the RT MCP server.

1. In the pasted code, edit the `%QUEUE_REPO_MAP` hash at the top, so that each queue you want triaged maps to its DAIV `repo_id`, for example `group/project`.

1. Leave **Custom condition** empty.

1. Save the scrip.

A queue can map to several repositories. To have one agent session work across them, send them as one `repos` list with `"shared_session": true`. Without `shared_session`, each repository runs as a separate job. See [Multi-repository sessions](https://docs.daivagent.com/dev/features/jobs-api/#multi-repository-sessions).

### Attach the scrip to queues

The **Applies To** list and the keys of `%QUEUE_REPO_MAP` must stay in lockstep. For a queue where the scrip runs but no repository is mapped, the scrip logs a warning and skips the ticket: it changes nothing and submits no job. Every repository the map names must also be on RT's service account's list, or DAIV refuses the job with `404`.

Start with a single pilot queue, and add more only after the pilot looks healthy.

1. In the RT admin UI, open the scrip's **Applies To** tab.
1. Select the pilot queue.
1. Save the change.

## Verify the pilot

1. File a test ticket in the pilot queue.

1. Follow the RT log, for example with `tail -f /var/log/request-tracker4/rt.log`, or your RT log path.

1. Look for this line:

   ```
   daiv-triage: submitted job <uuid> (batch <uuid>) for ticket <id> (queue=... repo=...)
   ```

1. In DAIV, open **Sessions** and, under **Everyone**, confirm that RT's service account has a new `API Run` session for the target repository.

1. Wait a minute or two for an internal comment with the triage report to appear on the ticket.

If no comment appears, check the session's detail page: the agent may have failed mid-run, or failed to post through the RT MCP server.

## Troubleshooting

| Symptom                                                        | Likely cause                                                                                                                                                                           | Fix                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| -------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| No log line at all after ticket create                         | The scrip is not attached to the queue, or its condition or stage is wrong                                                                                                             | Re-check the scrip's **Applies To** list, and confirm Condition=`On Create` and Stage=`TransactionCreate`                                                                                                                                                                                                                                                                                                                                        |
| `DAIV_URL or DAIV_API_KEY not set` in `rt.log`                 | RT did not reload `RT_SiteConfig.pm`                                                                                                                                                   | Reload RT, for example with `apache2ctl graceful`                                                                                                                                                                                                                                                                                                                                                                                                |
| `queue '<name>' in Applies-To but missing from QUEUE_REPO_MAP` | **Applies To** and the inline map drifted apart                                                                                                                                        | Add the queue to `%QUEUE_REPO_MAP` with its repository, or remove it from **Applies To**                                                                                                                                                                                                                                                                                                                                                         |
| `failed to submit job … 401`                                   | Wrong, expired or revoked DAIV API key                                                                                                                                                 | On RT's service account's page, create a new key, put it in `RT_SiteConfig.pm`, and revoke the old one (see [Create and revoke a service account's API keys](https://docs.daivagent.com/dev/getting-started/accounts/#create-and-revoke-a-service-accounts-api-keys))                                                                                                                                                                            |
| `failed to submit job … 404`                                   | The repository is missing from RT's service account's list, or DAIV can't reach it                                                                                                     | Add the repository on the service account's page (see [List a service account's repositories](https://docs.daivagent.com/dev/getting-started/accounts/#list-a-service-accounts-repositories))                                                                                                                                                                                                                                                    |
| `failed to submit job … 400`                                   | The request names no `agent_model`, and RT's service account and DAIV have no default model; or RT's default model can't be used now, for example because its provider is switched off | Set a model in the **Model** section of RT's service account's page, set a system default model, or add `agent_model` to the scrip's request. A model set only in `.daiv.yml` does not count. While RT's default model can't be used, every active admin gets a notification and a **Can't run** item, as [A service account that can't run](https://docs.daivagent.com/dev/getting-started/accounts/#a-service-account-that-cant-run) describes |
| `rate-limited for ticket … 429` (warning)                      | The jobs API rate limit was exceeded                                                                                                                                                   | Raise the rate (see [Rate limiting](https://docs.daivagent.com/dev/features/jobs-api/#rate-limiting)), or give a queue that needs its own rate limit its own service account (see [Cost considerations](#cost-considerations)). The scrip logs it at `warning`, so you can alert on `error` only                                                                                                                                                 |
| `failed to submit job … <other non-2xx>`                       | DAIV returned a 4xx or 5xx other than a rate limit                                                                                                                                     | Check the DAIV sessions list and access log. The log line holds the status line and body                                                                                                                                                                                                                                                                                                                                                         |
| `exception in triage scrip: daiv-triage timeout`               | The 10-second hard ceiling tripped, usually on DNS resolution or a stalled TLS handshake                                                                                               | Check DNS and the network from the RT host to `$DAIV_URL`, and the certificate chain if you use HTTPS                                                                                                                                                                                                                                                                                                                                            |
| `exception in triage scrip: <other>`                           | An unexpected `die` from LWP, the RT ticket object or elsewhere                                                                                                                        | Inspect `rt.log` around the timestamp: the captured `$@` points at the source                                                                                                                                                                                                                                                                                                                                                                    |
| The job completes in DAIV but the ticket has no comment        | The RT MCP server's RT user lacks comment rights on the queue, or the MCP call failed                                                                                                  | Grant that user the `CommentOnTicket` right on the queue, and inspect the run's tool calls in the session detail                                                                                                                                                                                                                                                                                                                                 |

## Cost considerations

RT's thinking level and model are set on its service account, in the **Model** section, not in the scrip. A high thinking level gives better triage and costs more. With no model set on the account, the run uses the model DAIV resolves for the repository (see [Model overrides](https://docs.daivagent.com/dev/customization/repository-config/#model-overrides)). To run RT's tickets on the most capable model, set that model in the **Model** section. A change there reaches only the sessions RT starts afterwards.

For high-volume queues:

- Lower or clear the thinking level in the **Model** section of RT's service account's page for a cheaper first pass.
- Give a queue that needs its own rate limit its own service account, set up as [Set up RT's service account](#set-up-rts-service-account) describes, so one busy queue cannot use up another's allowance. The jobs API applies one site-wide rate to each account separately, and you cannot set it lower for one account (see [Rate limiting](https://docs.daivagent.com/dev/features/jobs-api/#rate-limiting)).

## Files

- [`rt-daiv-triage.scrip.pl`](https://docs.daivagent.com/dev/integrations/rt/rt-daiv-triage.scrip.pl): the scrip body to paste.
