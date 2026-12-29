# Portal User Guide

[简体中文](../../zh/Agent接入指导/Portal使用指南.md)

The Portal uses the memory instance your app already connects to. Once memory integration is set
up, open **Memory Management** from the app to view and manage personal memories available to the
current user.

## Open the Portal

Use the entry point for your integration to get a launch link for the current user. Request a new
link each time and pass the full URL, including the fragment after `#`, to a browser on the machine
serving the Portal. The link grants one-time access. Keep it out of logs and bookmarks.

### SDK or HTTP through a Provider

Reuse the `AgentMemoryMemoryProvider` already initialized with the app's identity and memory
scope. For example, a desktop app can attach this callback to its **Memory Management** menu.

```python
import webbrowser


async def open_memory_portal(provider):
    """Open a fresh Portal link in the desktop browser."""
    url = await provider.open_portal()
    if url is None:
        return False
    return webbrowser.open(url)
```

A web app opens the returned link in the current user's browser. If the host normally initializes
the Provider on the first conversation, complete the same initialization and scope binding before
offering the action. The host can use `provider.portal_status["supported"]` to decide whether to
show it.

Set page options with the Provider's `portal` constructor argument, for example
`portal={"language": "en"}`. When Portal is enabled, the SDK Provider attempts to start a local
page server during initialization. In HTTP mode, the Portal uses the memory service's existing port.

| Option | Usage |
| --- | --- |
| `enabled` | Controls the Provider's Portal action. Defaults to `True`. |
| `port` | Page port in SDK mode. The default, `0`, lets the system choose an available port. You can also set a fixed port. |
| `language` | Starting language for new links in SDK and HTTP modes. Use `en` for English or `zh` or `zh-CN` for Simplified Chinese. An omitted or blank value uses Simplified Chinese. |
| `instance_id` | Identifies an SDK document memory instance in a shared Portal. Defaults to `default`. Give each independent instance a distinct ID and reuse that ID when it restarts. |

SDK document memory instances under the same OS account share a Portal when they use the same
fixed local Markdown directory and read from the same local SQLite index. Use absolute paths for
both. On Windows, both must be on local NTFS storage. In a shared Portal, select the instance you
want to configure in **Configuration**.

### Direct SDK Runtime integration

If your app uses `assemble_runtime()` directly, attach a Portal to the existing `runtime` once at
startup. Pass the host's trusted identity callback as `get_current_user_context`. When handling
memory or settings requests, the Portal calls it again and checks that the identity matches the
one bound at startup.

```python
from jiuwen_memory_entry.portal.hosting import start_portal

portal = start_portal(runtime, security_provider=get_current_user_context)
```

Call `portal.launch_url()` each time a user opens the page. When the host exits, call
`portal.close()` before closing the Runtime.

### Direct HTTP API calls

From the host, send `POST /portal/api/launch` to the running HTTP service using the current
user's memory service credentials. This example uses local port `8137` and a Bearer credential.
Set `MEMORY_ACCESS_TOKEN` in your terminal to the memory service credential. For local testing
with a fixed `dev` identity, you can omit the `Authorization` header.

```bash
portal_base_url=http://127.0.0.1:8137
curl -fsS "${portal_base_url}/portal/api/launch" \
  -H "Origin: ${portal_base_url}" \
  -H "Authorization: Bearer ${MEMORY_ACCESS_TOKEN}" \
  -H 'Content-Type: application/json' \
  --data '{}'
```

Open the returned `portal_url` in a local browser. The HTTP Portal requires a loopback address and
the port the service listens on. Set `Origin` to the address used in the request. To bind writes to
an existing memory rail, pass its `space`, `agent`, and `session` in `write_target`. See the
[Portal API specification](../../specs/S02-memory-api.md#portal-页面操作与接口对应).

### Embed the Portal in the host's settings page

Get a fresh link for the current user and set the full URL as the iframe's `src`. The browser must
be able to reach the Portal at its loopback address. Hosting pages can embed the Portal without
configuring an origin allowlist. Remove any previous iframe origin settings when upgrading.
Request a new link each time you mount the iframe.

## Connect local Agent clients

Open **Agent connections** in the sidebar of your personal HTTP Portal. Scan for clients and select a client to connect. Its MCP tools read and write to the memory instance that currently serves the Portal. The page displays the target HTTP address.

The list shows one row per client instance, including Codex, DSH Desktop, DSH Web UI, Hermes, and WorkBuddy Community. Each discovered named Hermes profile also gets its own row.

On Windows, select **Scan again** after installing DSH Desktop or WorkBuddy Community, even before you first open the client. Portal identifies the installation without requiring a specific version number. Scanning does not create files. When you select **Connect**, a first-launch DSH Desktop candidate creates the missing desktop profile, and WorkBuddy Community creates its missing user directory before writing MCP and Skill configuration. DSH Web UI initializes its own configuration directory.

HTTP Portal connections record the current HTTP address and the installation credential directory in the client configuration. Connections from the resident service record its service directory. If an older installation uses a custom directory, set `JIUWEN_MEMORY_HOME` to that directory in both the client and verification environments. Local Codex hooks also use this environment variable to locate a custom directory.

- **Scan clients** to discover clients. Select **Connect** in an available client’s row to configure that instance. Clients that lack the requirements for connection show **Not found**.
- When a discovered Codex, DSH, or Hermes client is not yet ready, its row can offer **Set program path**. Enter the absolute path to a local executable accepted by that client. Portal binds the path only to that instance and scans again; this does not enable automatic connections or periodic scanning. WorkBuddy does not support this action.
- **Enable automatic connections** scans and connects available clients to the current instance immediately after confirmation. The same memory service checks again about every 24 hours while it runs. **Turn off automatic connections** stops periodic checks.
- All four client families get MCP memory tools. Connecting Codex to the resident service also enables automatic recall and capture of exchanges for bound tasks. Importing existing memories requires separate consent.
- After connecting WorkBuddy Community, open **Connector Management** in the WorkBuddy client, select **Custom Connector** in the upper right, then authorize and enable Jiuwen Memory. WorkBuddy blocks the memory tools until this step is complete, so conversations cannot load or write memories yet.
- **Connected** means the Portal completed the memory MCP handshake and wrote the client configuration. WorkBuddy also requires the authorization above before its tools appear in conversations. Select **Verify connection** in the client’s row to check the settings the Portal can verify (also shown directly for older installations marked **Needs verification**). The button shows **Verifying…**, followed by **Connection verified** or the issue to address inline. If the `mcp` package is missing, update JiuwenMemory in the indicated Python environment and retry.
- Select **Disconnect** in a connected client’s row and confirm. Future automatic scans skip that instance. Select **Reconnect** when it is discovered again to restore the connection.

Disconnect removes entries that still match the installation record and identifies changes kept on disk. If an operation times out, scan again to see which clients connected. If a name conflicts with an existing entry, check that client’s configuration before retrying.

If cleanup is still pending after disconnecting DSH, the local Portal shows a retry command when it can identify a single installation. Check that DSH is available, then run the command in a local terminal. On Windows, use PowerShell.

After an upgrade or reinstall, select **Retry connection** if the standard DSH MCP entry still points to the same local service directory and the old installation directory is already gone. Reconnect DSH Desktop and Web UI separately.

To switch services, disconnect from the original service first. If the original local installation record still exists, you can use the new CLI to run `jiuwen-memory disconnect <old-install-id> --home "<original-service-directory>"`. Use the full `JIUWEN_MEMORY_INSTALL` value from `profiles/desktop/cordis.patch.yml` or `profiles/web/cordis.patch.yml`. If the old entry lacks a service directory, back up the configuration and follow the ownership checks shown in Portal. Keep installation directories intact.

The HTTP Portal supports both manual and scheduled connections for MCP memory reads and writes. The resident service management page, opened with `jiuwen-memory portal`, also supports local client hooks. In-process SDK Portals display the supported client catalog.

#### Import existing WorkBuddy memories

Use a personal HTTP Portal with a fixed write target or a local Operator Portal bound to a project. Under **Agent connections**, find WorkBuddy. Select **Import history** and expand **Choose what to import** under **Import existing memories**.

- **Long-term facts and experience** reads `MEMORY.md` in the user directory and in authorized project memory directories.
- **User profile** reads completed entries in `USER.md` and the visible content of cached profiles. It skips empty templates, timestamps, versions and raw JSON.
- **Memory logs** reads logs in memory directories, including dated project files. This option does not import chats.

Each time you open the dialog, user memories and all discovered projects are selected by default. **Source paths** shows the first selected directory and the number of additional projects. Hover over it to see all selected paths. Community Edition usually stores user memories in `~/.workbuddy`. If it contains one `user-<ID>-personal` directory, the importer looks there first for each of `MEMORY.md` and `USER.md`, then checks the root for missing files. If several personal directories exist, the importer skips account data to avoid mixing accounts.

When projects are available, **Include project memories** starts collapsed and shows the selected count. To import only user memories, expand it and clear **Select all projects**. Search by name or path is available when there are multiple projects. **Select all matches** affects only matching projects. Clearing the search keeps your selections.

To import only projects, clear **Include user memories** and keep **Import existing memories** selected. Keep **Long-term facts and experience** and **Memory logs** selected to include both `MEMORY.md` and dated files.

For Community Edition with the default user directory, Portal looks for workspaces directly under `~/WorkBuddy`. For other locations, set `JIUWEN_WORKBUDDY_PROJECTS` on the server before starting the HTTP service. Use absolute workspace paths, for example `$env:JIUWEN_WORKBUDDY_PROJECTS = 'D:\projects\app;E:\work\demo'` in Windows PowerShell. On macOS and Linux, separate paths with `:`.

Select **Allow reading and preview**, check the scope and counts, then select **Confirm import**. Filter by WorkBuddy in the memory library and search for the text. Repeating the import skips unchanged entries. Previously imported cache fragments are not automatically purged.

## Import historical memories from an Agent

1. Open **Agent connections** in a local personal HTTP Portal that supports imports. Select **Import historical memories** on a connected client's row.
2. Review the source paths and choose **Import existing memories** or **Extract memories from chat history**, as available. Select chat history explicitly. Expand the existing memory options to select items such as user profiles or memory logs.
3. Select **Allow reading and preview**, review the counts and any listed processing services, then select **Confirm import**. The import writes to the current memory library and preserves the original client files.
4. After closing the dialog, follow the running task in **Agent connections**. Open the same client's import dialog to see its last result and details, retry available failures, or extract conversations again when offered. A standard repeat import skips processed source items with existing results and picks up new or changed items.

DSH Desktop and Web UI share official conversations under the same configuration directory. You can import with only Web UI connected. If you connected both clients separately, select conversation history on either card and import once. Both cards show the same progress and results. Existing community `dsh-tui` configurations and credentials remain with their original installation. Portal keeps that client and its separate conversation storage outside the import workflow.

## View and manage memories

1. **Memory Overview** shows all records, active memories, correction history, forgotten and archived
   records, and the number of distinct source apps. **Daily additions** covers the last 365 days in
   your browser’s time zone and includes records in every status. **Memory sources** shows
   each source’s share of active memories, including records with an unknown source. Select a
   record count or a source in the chart to open its list.
2. **Memory Library** shows active memories by default. Use **Search by Text** to match content or
   tags and **Filters** to narrow the list by source app, Agent, project, or memory class. To ask
   a question in **All Memories**, switch to **Search by Meaning**, enter the question, set a
   source or result limit as needed, and select **Search**. Search by meaning only supports
   filtering by source app.
   The **User Profile**, **Project Knowledge**, and **Procedures** tabs open their
   corresponding views.
3. Select **Add Memory**, enter the content and an optional project, and select **Save Memory**.
   If the host has bound a memory rail, the new record uses that scope and its Agent is locked.
   If the Agent field is editable, leave it blank to save a personal memory.
4. Select **Correct** on an eligible active record or in its details. Edit the text and select
   **Preview Correction**.
   - Strikethrough marks removals in the original. Underlining marks additions in the draft.
     For example, changing 650 to 605 highlights both amounts. For long or extensive edits,
     the preview may show both texts in full without highlights.
   - Select **Back to Editing** to revise the draft. Only **Confirm Correction** saves it.
     The previous version remains available under **Correction History**.
   - To remove a record from the active list and default search, select **Forget** and confirm.
     It remains visible under **Forgotten**.
5. Select individual records or use **Select This Page** to copy them or export Markdown or
   JSON. **Forget Selected** is available when every selected record is active. The Portal
   processes each record individually and reports any failures when it finishes.
   - To compare versions, set the status to **All** and select both entries on the same page.
     Choose **Export Markdown with Sources** to include the status, source app and recording time
     above each entry in a separate blockquote. The filename ends in `-with-source.md`. Bound experience entries show
     the update time. Times use the browser's local time zone.
   - A correction and its previous version can share a timestamp. Use **Active** and **Superseded**
     to tell them apart. If any selected record cannot be read, no file is downloaded.

Select **English** or **中文** in the top bar to switch the interface language. Current filters
and search results stay in place.

## Browse task memory

Open **Task Memory** from the sidebar. Filter by **Incomplete / Completed** or type to search task titles and descriptions. Select **Search** or press Enter to also search visible memory text.

Open a task to switch between **Sources** and **Timeline** and read the original text. Matching keywords have a pale yellow background. The selected memory has a warm background and amber border. The registry states `open` and `closed` display as **Incomplete** and **Completed** respectively. Memory text does not change the registered state.

**Find a task when titles match.** Select **Copy task ID** in the task details and save the full ID. If the browser blocks clipboard access, select the ID and copy it manually. Paste it into the search box on the **Task Memory** list to find the task again, even when the catalog is too large to load. If the task does not appear, check the status filter and your read access to the current space.

The host must bind the page to the space where its tasks are registered. For HTTP set `http.portal_task_space` on the server. For an SDK Provider set `portal={"task_space": "space-name"}`; a host holding the Runtime directly can use `portal.launch_url(task_space="space-name")`. The local service gives precedence to the installation's fixed project. A binding does not grant access: space and record read permissions still apply. The task page is read-only and does not change the memory library.

## Video memories submitted through the SDK

Video cards offer five filters: All, Knowledge and tutorials, Life and observations, Film and entertainment, and Other. New videos receive one category during tag generation; older videos default to Other. Open a card and change Video category below the pictures to save it immediately. Tags and memory text are preserved. Category filtering combines with existing filters; an empty category still allows switching back to All.

Once the host configures native video understanding, ASR, Embedding, local video import roots and FFmpeg, keep using the existing SDK video tool or native video API. A Portal upload is not required. After memory commits, the kernel registers the resource and asynchronously generates clip pictures, a cover and a sprite preview. Open the Portal for the same memory instance and Scope, then use **Memory warehouse → All memories** in text browsing mode. Pending pictures show a preparation status; completed cards link pictures to the corresponding clip text and saved tags.

Both ordinary SDK and cross-process shared Portals support authenticated pictures. Browser video upload is not available in the SDK Portal; the host manages video models. Only a managed copy is released after verified archiving. The caller's original video, including files in the Swarm workspace, is retained.

New video ingestion requires an Embedding configuration loaded by the running service. Save Embedding settings and restart before submitting videos; existing cards remain accessible. Embedding changes do not rebuild old vector indexes automatically. An HTTP host bound to one shared video normalizer can apply video-understanding and ASR settings to new videos immediately; running videos keep their original clients. Hosts without this binding still require a restart. A successful save does not confirm remote model health.

By default, effective local_media_roots produce a private sibling `.memory-video-<configuration fingerprint>` directory. Hosts can configure globals.video_archive with an explicit root and Scope bindings, or set it to False to retain parsing without automatic pictures. Managed directories must be writable and outside another user's admitted import root. Memory commits and picture archives have separate status. Retrying pictures does not rerun perception. Uncertain interrupted writes require reconciliation; persisted completion receipts can resume archiving. Historical videos without registered resources are not automatically reparsed.

## Change model settings

1. Open **Configuration**. If you see a **Configuration Instance** dropdown, select the
   instance you want to configure.
2. When several models are available, edit the card for the model you want. Expand **Advanced Parameters** to edit temperature, timeout, and related fields. When switching model services, enter the full URL, model
   name, and API key for the new service. When staying on the same service, leave the API key
   blank to keep the existing credential.
3. Select **Preview Changes**, review the changes, and select **Save and Apply**. Once the page
   confirms that the settings were saved and applied, new model calls use them. If it shows
   **Saved, pending application**, select **Retry Applying Saved Settings**.
4. To remove a saved override, select **Restore Startup Value** next to the field, preview the
   change, and confirm. The instance loads saved changes the next time it starts.

Editable settings depend on the host's permissions and configuration storage. The page marks
read-only fields and shows a message when configuration is unavailable.

## Troubleshooting

| Symptom | What to do |
| --- | --- |
| The page says the session has expired | Reopen it from the app or call the HTTP launch endpoint again. Use a fresh link each time. |
| The SDK cannot open the Portal | Check `portal_status["reason"]`. If a fixed port is in use, free it and try again, or set `portal.port` to `0` and restart. If shared instances have the same ID, assign a distinct ID to the conflicting instance and restart it. |
| The HTTP launch endpoint returns `404` or `401` | For `404`, check the loopback address, the service's actual port, and the `Origin` header. For `401`, check the access credentials. |
| An existing memory is missing from the list | Open **All Memories** in **Memory Library**, clear the search text and filters, and select the **All** status. Confirm that the record was written to the current memory instance and that the signed-in user has permission to view it. |
| Memories are visible and model settings are read-only | Have the host check that configuration management is enabled, the configuration store is writable, and the identity has permission to edit settings. HTTP enables configuration management automatically only for a declared fixed personal identity. A host can also configure its own storage and authorization. |

For more integration options, see the [Portal design](../../features/entry/F01-personal-memory-portal.md#6-启动与打开页面).

## Browse experience memory

Pass `experience_space` in the JSON body of `POST /portal/api/launch` or as a keyword to the SDK Portal handle’s `launch_url`. Open the link and choose Memory Library → Experience Memory to search, filter by category and inspect read-only details. Links without a bound space retain the personal memory view.
