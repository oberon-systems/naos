# 10 — Web UI

## Prompt

Build the HTMX dashboard after backend security boundaries are implemented.

Views:

- Runs list;
- Run detail;
- console: the terminal in the Run panel and in its detached window carries
  `A−`, the size and `A+`. The size, 8 to 24 and by default 12 in the panel
  and 13 in the window, is kept in the browser for each of the two views, and
  a click on it returns to the default. The viewer holding the keyboard sets
  the guest's grid with it, so a larger font leaves fewer columns and rows; a
  viewer without the keyboard shows the holder's grid and may draw smaller
  than its size to fit it;
- logs;
- network/shell/MCP/model events: the `Gates` tab of the Run detail, after
  `Logs & Audit`, switches between the gates the Run's policies name. The
  network view shows the policy in force and when the runner configured it,
  allowed and denied counts, the hosts the Run reached grouped by host,
  protocol and rule with the denied ones first, and the requests with the
  filters All, Allowed and Denied; a request opens its audit event, and a
  host or a reason the guest sent shows as plain text. The shell view, shown
  even for a Run without a shell policy, lists the granted capabilities and
  the guest mount roots, the calls grouped by capability and path with the
  denied ones first, and the calls with the same filters; a path and a reason
  show as plain text, and no command output or file content is ever shown.
  The model view lists the providers with their models, rate and credential
  name, the allowed and denied calls and the slowest one, the tokens spent
  against the budget and the requests of each provider against its rate per
  minute, the calls grouped by provider and model with the denied ones first,
  and the calls with the same filters; a refused call names its category, and
  no prompt, completion or key is ever shown.
  The MCP view shows the policy the Run holds, the allowed and denied calls
  and the secrets read, a timeline with the policy in force, each server's
  calls per minute and numbered markers for the gate events listed below it,
  the rule budgets with what each spent, the calls grouped by server, tool
  and resource with the denied ones first, and the calls with the filters
  All, Allowed, Denied and Secrets. A denied call names the rule that denied
  it or whose budget is spent. The Secrets filter lists every name the agent
  asked for, granted or not, notes that a value read belongs to the agent,
  and shows the calls to the `secrets` server with the name only; no
  argument, result or secret value is ever shown;
- filesystem diff, with the content of the picked file entry: the host and
  agent sides scrolled together, the lines that differ marked, a jump to the
  next difference and bytes that are not text shown as hex. Both sides are
  read in ranges as the operator scrolls, up to the first 8 MiB of a side
  (the page then says it shows only the first 8 MiB), and rendered as
  inert text: no markup, links or terminal escapes are interpreted and every
  byte is kept. A directory and a rejected entry have no content. Every guest
  path in the list and the reader shows a control, bidi or zero-width
  character spelled out as `\u202e` or `\x1b`, so the name on screen is the
  name that is merged;
- merge approval;
- suspend: the Run panel of a started Run carries `Suspend` and, once it is
  suspended, `Resume`, for a user holding `runs.operate`; neither asks to
  confirm, since each undoes the other. A suspended Run shows `SUSPENDED` in
  the panel and the Runs list, the State fact names who paused it, the
  terminal says it waits for a resume, `Merge now` is off and `Stop run`
  still works ([03](03-api-design.md#suspending-runs));
- merge now: the Run panel of a started Run carries `Merge now`, which asks
  for a checkpoint after a confirm ([09](09-overlay-and-merge.md#checkpoints)).
  When the API would refuse it, the button is off and its tooltip says why:
  no writable workspace, merge policy never, an image that cannot freeze its
  disk, or a checkpoint still open. The Changes tab then shows the
  checkpoint: collecting while the runner copies the disk, refreshed every two
  seconds, then the same review as the final merge, saying the Run keeps
  running, with `Reject checkpoint` in place of reject, and a banner once it
  is applied, rejected, cancelled or failed. A `CHECKPOINTS` card lists the
  earlier ones of the Run, and once the Run is stopped the tab shows the final
  merge. An entry an earlier checkpoint left out and the agent has not touched
  since carries a `left out before` pill, is counted on a card of its own and
  starts unselected, like a sensitive one;
- grants: a Run whose agent asked for something carries a `Grants` tab, with
  the count of waiting requests on the tab, in the header and as a pill in
  the Runs list. Each request shows the kind, the target, when it was asked
  and the agent's reason quoted under `THE AGENT'S WORDS`, as plain text, with
  `Allow once`, `Allow for N min`, `Allow for this Run` and `Deny` for a user
  holding `runs.operate` while the Run is STARTED. The grants in force are
  listed with what is left of them and `Revoke`, and the rest under History
  with how each ended; a refused request names its code in words. The
  Policies page carries the grant window, set by a user holding
  `policies.write` ([08](08-mcp-gate.md#grants));
- profiles: the form and the New Run dialog pick an `a2a` and a `browser`
  policy beside the other five, and a profile stored without one reads as
  none;
- browser ([17](17-browser.md#web-ui)): the `browser` policy form picks a
  sandbox image and a network policy and asks the limits in KiB. A Run with
  a browser policy carries a `Browser` tab, for a user holding
  `runs.operate`, with the live screen, `Take over` and `Hand back`;
- sandboxes ([15](15-sandbox.md)): the Sandboxes page, after Profiles, lists
  the sandbox profiles with their image, recipe digest, networks, runtime and
  branches, filtered by used and unused and found by name or image, and the
  branches the runners report, filtered by ready, building and failed. A
  profile opens a panel with its facts, its recipe, the `a2a` policies naming
  it and its branches. A user holding `profiles.write` creates and edits one,
  where the image select offers only images tagged `sandbox`, and deletes
  one no `a2a` policy names; one that a policy names is refused up front with
  the API's sentence. A user holding `runners.manage` deletes a branch after
  a confirm that shows its log tail;
- `a2a` policies: a form with an optional sandbox peer (its name, the
  sandbox profile it starts and the skills), up to 8 remote agent peers added
  with `+ Add remote agent`, each a peer name and an enabled agent of the
  registry, and `max_tasks`; run peers and a `SERVE` section with the
  accepted callers ([16](16-a2a-agents.md#run-peers-in-the-web)); the detail
  shows the peers, the skills granted and not, what it serves and where the
  policy is enforced, and a Run holding it shows an `A2A` card with its
  tasks;
- A2A ([16](16-a2a-agents.md)): the `A2A` page, after MCP, lists the
  registered remote agents with their card state (`PINNED`, `CARD CHANGED`,
  `DISABLED`, `NOT PINNED`), card url, credential name, limits, the policies
  naming them and the Runs holding them, filtered by pinned, not pinned,
  disabled and unused and found by name, url, secret or policy. An agent
  opens a popup with its entry, policies, Runs and card: `Read card` asks a
  runner for it and shows it in full with its digest and whether it matches,
  and `Pin card` pins the digest read. A user holding `a2a_agents.write`
  registers and edits an agent (credential by name, Bearer or a named
  header, timeout, calls per minute and message limit), disables it after a
  confirm that names the Runs it leaves, and enables it again;
- policies, immutable: find by id or digest, read the resolved document and who uses it, create one of each kind, and delete one that no profile names and no Run took, after a confirm; a policy in use opens a refusal instead;
- models: the `model` policy kind with its providers, credential names and token budget (a new form starts at 2000000 input and 200000 output tokens, a provider starts as openai with its real URL, the next one added starts at the next API not yet in the form, picking another API among openai, anthropic and gemini changes the name and the URL unless one was typed, the credential is picked from the existing secrets and nothing else is accepted, a bad name is explained in words, the models of that API are offered beside any typed name, and an anthropic provider picks its access, api key or subscription, where a subscription offers only secrets with a mount and a `+ New secret` link that opens the secret form with Mount on, names the claude harness it needs and is tagged in the policy view; a Start models section picks the model each agent starts on, offering only models of the apis the agent speaks, with the first of them as the empty choice, shown as `first model · <name>`, and the policy view lists them), picked in the new-run dialog and the profile form; the Run overview shows calls and tokens spent against the budget and the last refusals;
- MCP: the `MCP` page lists the built-in and external servers with their
  url, credential name, limits, the policies that name them and the Runs that
  hold them; a server opens a popup with its entry, its policies and Runs and
  its calls of the day. An external server is registered, edited, disabled
  after a confirm that names the Runs it leaves, and enabled again. A plain
  http url is tagged `plain http`, and one off loopback is warned about, in
  the form as soon as the url changes and in the popup, as unencrypted and
  reached only when the runner lists it;
- `mcp` policies: the detail lists the rules by their index, the servers they
  name and the secrets granted to agents; the form edits the rules and the
  grants, each a secret by its exact name with an optional read budget, and
  whether the agent may list the granted names. `Form` and `JSON` switch the
  rules between rows and their JSON, and back while every field fits a row.
  The tool field and the JSON editor suggest the tools the rule's server
  lists, with a `drop_*` choice for a prefix and a line saying which runner
  listed them and when;
- the Run overview shows an MCP card: the policy the Run holds and the one it
  was created with, its calls and secret reads, the servers it holds now and
  the policy history. `Change MCP policy` edits what the Run holds, kept
  temporary or saved as a new policy, or picks a stored policy, and asks to
  confirm with the servers and secrets the agent gains or loses;
- secrets, write-only: see state, expiry, who names and which Runs hold each one, create, rotate, re-date and delete; a value is typed once and never rendered, and keeps a final newline, which a mounted file and `secrets__get` get as typed and a header to an MCP server or a model provider drops; Mount yes with no path takes `/run/secrets/<name>`;
- every refusal of the API is a code and an error id ([03](03-api-design.md#refusals)), and the web shows its own sentence for the code with the id, never a text of the API; a code it does not know reads `The api refused this.`, and a test fails on any code the API can answer that has no sentence;
- images: the catalog, registering one, and deleting one from its popup after a confirm; an image a Run that has not ended still boots is refused with the Runs named. Registering takes the build's agents manifest as an optional file, which the browser reads and the dialog summarizes before it is posted, saying whether its sha256 is the digest. The popup's Agents tab lists every agent naos knows as in the image, not in it, or not stated for an image registered without a manifest, with its apis, access, and the profiles and Runs that use it; Facts counts them. The new-run dialog offers only the agents of the chosen image.
- login: every page but `/login` asks for a session, and a refused or locked login says so without naming which part was wrong. A user whose password was given by an admin, `admin`/`admin` included, lands on the password form and reaches nothing else until it is changed. The top bar shows the user's menu: name, when the session ends, change password and log out;
- users and groups, only for a user holding `users.manage`: the Users page lists every user with its state, groups, features and the age of its password, and a row's `Manage` menu renames, resets the password, disables, enables and deletes, the last three after a confirm. A refusal of the API, such as the last admin, is said in the same dialog. The Groups page lists each group with its kind, members and features; a group opens a form of feature checkboxes and members, which change at once, and `admins` opens read-only;
- runners: the runner popup's Overview carries a DIRECT CONSOLE card with its state, the address naos-cli dials and the start and end of the certificate's sha256; `Change`, for a user holding `runners.manage`, opens a form that turns it on or off and sets the address and the port;
- buttons a user's groups do not grant are not drawn, and every audit row names the user that caused it.

Every form checks its required fields in the browser (`required`, `pattern`, `:user-invalid`): a field left empty turns red with a short message under it once the operator submits, nothing is red before that and nothing is sent. The API check stays and names the field. Buttons that only add or drop a row skip the check.

Every answer names the build in `X-Naos-Build`, an id of all its static files, and a page holds the one it was loaded with. A page left open across an upgrade reloads at the first htmx answer of the new build, so it never runs the scripts of the old one; pages and static files are revalidated (`no-cache`), and a static url carries the hash of its file.

Run creation should make image, agent, host directory, mount mode, network/shell/MCP/model policy, merge policy, timeout, and runtime settings explicit.

The UI is never the authorization boundary. Every action is authorized by the API. Dangerous actions require confirmation. Never display secrets.
