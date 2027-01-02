# Chrome configuration

Personal Chrome profiles are configured here, in git, instead of through Chrome Sync: extensions, appearance, startup,
site settings and privacy preferences. `make apply CHUNK=chrome` applies them on Linux and macOS (the `chrome` chunk,
inside the desktop role; `make apply CHUNK=chrome` runs it too), and `make verify CHUNK=chrome` checks them
(`chrome-profiles`, `chrome-policy`; `make smoke-test` adds `chrome-extensions`). Bookmarks are separate:
[chrome-bookmarks.md](chrome-bookmarks.md). The variables are in `roles/desktop/defaults/main.yml` (Chrome section).
Override them in `config.yml`, and put private values (site lists) only there.

## Profiles

Chrome has no per-profile policy: machine policy reaches every profile, a work profile included. So "personal profile"
is decided per profile, from `Local State`: a profile is personal when its signed-in Google account is a consumer
account (`hosted_domain` `NO_HOSTED_DOMAIN`, not managed) in `desktop_chrome_personal_domains` (gmail.com,
googlemail.com) and signed in (`gaia_id`). That is stricter than the bookmarks installer's domain-only match, since
these settings are rewritten on every run: a profile that is signed out or unknown is left alone. Work, signed-out and
other profiles get only the page zoom. If `Local State` cannot be read, no profile counts as personal: the run sets only
the zoom and warns, and the checks warn. The audit output names profile directories, never accounts.

### Names in the profile picker

`make apply CHUNK=chrome` (`files/chrome.py names`) names two profiles so the picker tells them apart, both signed in to
one person's name otherwise:

- the one in directory `Agents` (which `chrome-agents` has Chrome create): `agents_chrome_profile_name`, `Agents`, with
  an orange theme and an origami fox avatar;
- the main personal one (`desktop_chrome_main_profile_directory`, `Default`): `desktop_chrome_main_profile_name`,
  `Personal`. Set your own in `config.yml`.

Only Chrome's own names ("Person 1", "Your Chrome") or one the helper set before are replaced, so a name you chose
stays; `''` leaves the main profile alone. The main one must be personal (above), so a work profile is never renamed,
and no other profile is touched. Nothing is renamed when another profile already has the wanted name (the run says so).
The avatar and theme are set once, and only where none was chosen; change them in Chrome as you like. Chrome must be
closed. The picker may show the new color only after that profile has been opened once. If `Agents` does not exist yet,
run `chrome-agents`, quit Chrome and apply again. `desktop_chrome_manage: false` turns this off.

## Three levels

- **Enforced**: mandatory policy, `/etc/opt/chrome/policies/managed/laptop-setup.json` from
  `desktop_chrome_policies_enforced` (empty by default). Nobody can change it in Chrome (greyed out). Linux only, where
  machine policy is ours.
- **Default**: recommended policy from `desktop_chrome_policies_recommended`:
  `/etc/opt/chrome/policies/recommended/laptop-setup.json` on Linux, the user's `com.google.Chrome` defaults on macOS.
  The user can change it in Chrome and the choice persists; a recommended value only applies where the user has not set
  that setting. Where machine policy is ours; it then reaches every profile on that machine, so a work profile there
  gets the same defaults.
- **Reconciled**: each personal profile's `Preferences`, written by `roles/desktop/files/chrome.py` while Chrome is
  closed. The user can change it until the next run sets it back. Every machine.

**Whose policy is it?** Ours only on a personal machine (`profile: personal`) where nobody else writes Chrome policy. On
a work machine policy would reach the work profile, even before IT's files arrive. On a CSB laptop IT owns
`/etc/opt/chrome/policies/managed` (extension settings, a block list, GenAI settings), and two files setting the same
policy are undefined (the last name wins the whole key). So the role writes nothing under `/etc` on a work machine, when
`csb_detected` is true, or when any other file exists under `/etc/opt/chrome/policies` (an enrollment token included;
symlinks, hidden and unreadable entries count against it), and nothing under `/Library` on a Mac that is MDM-enrolled,
enrolled in Chrome Browser Cloud Management or has a configuration profile for Chrome (a Mac assigned to MDM but not yet
enrolled cannot be told apart without root). There, the default-level settings
that have a preference equivalent (`PasswordManagerEnabled`, `AutofillCreditCardEnabled`, `AutofillAddressEnabled`,
`BookmarkBarEnabled`, `BlockThirdPartyCookies`, `SafeBrowsingProtectionLevel`, `RestoreOnStartup` on Linux) are
reconciled into personal profiles instead, so there they are set back on every run; the others (`HttpsOnlyMode`) are not
applied.

**macOS limits.** Without MDM, Chrome reads `defaults` values as recommended policy only, so there is no enforced level,
and it ignores "sensitive" policies such as `RestoreOnStartup` (which is therefore not set; its preference is
tamper-protected on macOS, so the preference is not written there either). Chrome's data folder is protected by macOS
privacy controls: the reconciled settings and the audit need Full Disk Access for the terminal that runs make (System
Settings > Privacy & Security).

**Preferences writes.** Chrome rewrites `Preferences` from memory while it runs, so the helper writes only while Chrome
is closed (no live `SingletonLock`; on macOS quit it with Cmd-Q, closing the windows is not enough), atomically, keeping
the previous file as `Preferences.laptop-setup-bak`, and otherwise warns: quit Chrome and run it again. On macOS only
preferences Chrome does not tamper-protect are written (the `file_system_*` site settings and
`session.restore_on_startup` are, so they are not); Linux does not enforce that protection. The tests run a real
headless Chrome on a throwaway profile to confirm it applies and keeps what the helper writes (page zoom; a JavaScript
block with a per-site exception).

## What is set

"Ours" is a machine whose Chrome policy is ours (the Mac, a personal Linux machine); "CSB" a CSB laptop (see above).
"Before" is what the old laptop's and the Mac's personal profiles had, so the rows marked *change* are new behavior.

| Setting | Value | Ours | CSB | Before | Why |
| --- | --- | --- | --- | --- | --- |
| Password manager | off | default | reconciled | off | Bitwarden holds passwords ([password-migration.md](password-migration.md)) |
| Card autofill | off | default | reconciled | on: *change* | cards live in Bitwarden too (May 2026 hardening notes) |
| Third-party cookies | blocked | default | reconciled | Incognito only: *change* | cross-site tracking; Chrome's default allows them |
| Safe Browsing | enhanced | default | reconciled | enhanced | real-time checks |
| HTTPS-Only mode | balanced | default | not applied | Chrome's default | HTTPS first; internal hostnames exempt |
| On startup | continue where you left off | default (Linux) | reconciled | old laptop: same; Mac: new tab | macOS ignores it without MDM |
| Bookmarks bar | shown | default | reconciled | shown | bookmarks themselves: [chrome-bookmarks.md](chrome-bookmarks.md) |
| Color scheme | dark | reconciled | reconciled | dark | no policy sets it |
| Page zoom | `desktop_chrome_page_zoom` | reconciled, every profile | same | 100% | no policy sets it; fractional display scales |
| Site settings | `config.yml` only | reconciled | reconciled | per site | private |

Not managed:

- **Default search engine**: Chrome's default (Google) is what both machines use; `DefaultSearchProvider*` recommended
  policies can be added to `desktop_chrome_policies_recommended_extra` if that changes. Site-search shortcuts are
  managed: [Search engines](#search-engines).
- **Fonts and theme color**: both machines use Chrome's defaults. No policy sets them; the `webkit.webprefs` font
  preferences could be added to the reconciled level when there is something to set.
- **Chrome Sync**: should stay off in personal profiles (Settings > You and Google): Sync would carry settings
  (kept in `account_values`), themes and extensions between machines and fight the ones set here. The
  `chrome-extensions` check reports a personal profile with Sync on (`sync-on`); nothing turns it off. Signing in
  without Sync (account storage for bookmarks and passwords) does not carry settings and is not reported.
- **Passwords, cookies, history, sessions**, and anything in a work profile.

## Site settings

`desktop_chrome_site_settings` maps a type to `{site: allow|block|ask}` (images, javascript, popups, sound and
cookies take allow or block only); sites are `https://host`, `https://host:port` or `[*.]domain`. `desktop_chrome_default_site_settings`
maps a type to the default for every site. Types: notifications, popups, geolocation, media_stream_camera,
media_stream_mic, javascript, images, sound, automatic_downloads, clipboard, cookies. A site (or default) the role added
is removed from Chrome when it leaves the map; one the user had set in Chrome before is changed to the declared value
but never removed. Removal records follow the resolved profile directory and signed-in Google account.
Older directory-name-only records cannot authorize removal, so those settings may need manual cleanup. Example (`config.yml`):

```yaml
desktop_chrome_site_settings:
  notifications: {"https://app.slack.com": allow, "https://calendar.google.com": allow, "https://www.youtube.com": block}
  popups: {"https://bank.example": allow}
```

## Search engines

`desktop_chrome_search_engines` (tracked, generic public engines) plus `desktop_chrome_search_engines_extra` (`config.yml`,
for private ones) list `{name, keyword, url}`: type the keyword and a space in the address bar to search that site.
`files/chrome.py search` writes them into each personal profile's `Web Data` (the `keywords` table) while Chrome is
closed, keeping the previous file as `Web Data.laptop-setup-bak`. After a crash the preview recovers a private copy
with its SQLite journal. Apply takes the write lock and checks the rows again before backing up the database.
If no changes remain, it keeps the previous backup.
A missing keyword is added; one whose name or URL
differs is changed (an engine added in Chrome under the same keyword included); an engine the role added is removed
when it leaves the list, and one added in Chrome is never removed. The record of what the role added is
`~/.config/laptop-setup/chrome-search-engines.json`. URLs are https only, contain `{searchTerms}`, and may not carry a
credential-looking parameter. Work profiles are left alone: their site searches name internal hosts, and Chrome adds
those itself when the site is visited. A declared keyword that is one of Chrome's built-in engines' keywords is not added
(the run says so). The default search engine's row is never changed or removed. Chrome 157 and 158
stores a keyed hash of each engine's URL (`url_hash`); a row the helper writes has none (a changed row's is cleared),
and they do not check it: the tests confirm Chrome loads such an engine and lists it (`getSearchEnginesList`),
so a later Chrome that starts checking it fails that test. `make verify CHUNK=chrome` reports drift under
`chrome-profiles`. Undo: [rollout-recovery.md](rollout-recovery.md#chrome).

The list came from the old laptop's personal profile (2026-12-01): its user-edited engines, on https, less the ones
that were dead, broken or private. A Web Data this helper cannot read (a newer Chrome's schema) gives a warning, not a
failed run.

## Extensions

`desktop_chrome_extensions` (plus `desktop_chrome_extensions_extra` in `config.yml`) lists them by Chrome Web Store ID.
Both, and Chrome *policy* (`ExtensionInstallForcelist`, `ExtensionSettings`, `ExtensionInstallAllowlist`), can only name
IDs in the tracked `desktop_chrome_extensions_allowed` (`roles/desktop/defaults/main.yml`; `config.yml` cannot change it):
the external-extension files are written as root and Chrome on Linux installs them silently, so a new extension is added
there by PR (SECURITY.md, "User-level commands").
Where machine policy is ours they are installed as external extensions (`/usr/share/google-chrome/extensions` on Linux,
where Chrome adds them to every profile on the machine without asking; `/Library/Application
Support/Google/Chrome/External Extensions` on macOS, where Chrome asks once per profile). The user can remove one, and
it then stays removed in that profile. Dropping an extension from the list deletes its file, and Chrome then uninstalls
it from every profile on the next start, with its local data (uBOL's custom filters, for one). If the machine's policy
stops being ours, the files stay and the run warns. A file a package ships there (Fedora's GNOME Shell integration) is
never written or removed, and neither is one already there that the role did not write, on Linux or macOS (rpm and
dpkg are both asked, in the C locale, and a package database error counts as a package's). The root record is
`laptop-setup-chrome-extensions.json` in `/var/lib` (Linux) or `/var/db` (macOS). Files that differ from the role's copy
or have only the old user record are left for manual cleanup. On a CSB laptop an
external extension would also install into the work profile, so nothing is installed there: `make chrome-extensions`
opens the Web Store page of each missing one in its personal profile to add by hand. Everywhere, the `chrome-extensions`
check reports per personal profile a declared extension that is missing or disabled, and one installed by hand that is
not declared (declare it with `install: false` to allow it without installing it). Extensions that machine policy blocks
(by ID, or by a `*` block list without an allow entry) are not reported missing (Linux; macOS has no policy here). The
check is in `make smoke-test`, not in `make verify CHUNK=chrome`: extensions install at Chrome's next start, or by hand
on a CSB laptop.

Reviewed 2026-11-25 against the old laptop's and this laptop's profiles, the owner's May 2026 browser-hardening notes
and each Chrome Web Store listing. Every extension can read the pages it has access to, and an update can change its
code, so the list stays short and each entry has a reason.

Installed (`desktop_chrome_extensions`):

- **uBlock Origin Lite** `ddkjiahejlhfcafbddmgiahcphecmpfh`: the main content blocker. Manifest V3; it blocks through
  Chrome's declarativeNetRequest without reading page traffic itself and makes no network requests of its own. Full
  uBlock Origin (MV2) no longer runs in Chrome since 139.
- **Privacy Badger** (EFF) `pkehgijcmpdhfbdbbnkijodmdjhbjlgp`: the only way to send Global Privacy Control from Chrome
  (Chrome has none built in, uBOL sends none), plus click-to-load placeholders for embedded widgets. Its tracker lists
  otherwise overlap uBOL's, and it cannot take uBOL's rule capacity; keep its local learning off (the default).
- **Bitwarden** `nngceckbapebfimnlniiiahkandclblb`: the password manager. Keep "auto-fill on page load" off.
- **ChatGPT** (OpenAI) `hehggadaopoacecdllhhajmbjkdcmajg`: the owner's choice, for ChatGPT and Codex browser control. It
  has debugger, native-messaging and all-sites access, like Claude's.

Allowed, not installed (`install: false`):

- **Claude** (Claude in Chrome) `fcoeoabgfenejglbffodgkkbkcdhcgfn`: agentic browser use from Claude Code
  (`cper --chrome`). Install it by hand only in the Agents profile ([Agents and the browser](#agents-and-the-browser));
  an external-extension file would add it to every profile on the machine. Earlier versions of this role installed it
  that way and recorded that only in a user-writable file, which does not authorize removal. On such a machine, check
  that `fcoeoabgfenejglbffodgkkbkcdhcgfn.json` in Chrome's External Extensions directory is the one this role wrote,
  remove it by hand (needs sudo) and restart Chrome (it then uninstalls Claude, with its local data, from every profile
  it had put it in), then install Claude by hand in the Agents profile. To keep it in every profile instead, set
  `desktop_chrome_extensions_extra: [{id: fcoeoabgfenejglbffodgkkbkcdhcgfn, name: Claude}]` in `config.yml` (an `_extra`
  entry replaces the default with the same ID) and re-apply.

Not declared:

- **LastPass** `hdokiejnpimakedhajhdlcegeplioahd`: replaced by Bitwarden; the audit flags it while it is installed.
- **Vimium** `dbepggeogbaibhgnhhndojpepiihcmeb`: the owner's choice; not used today, and another all-sites extension.
- **Google Docs Offline** `ghbmnnjooekpmoecnnnilnnbdlolhkhi`: Chrome installs it itself (external), so it is not
audited.
- **GNOME Shell integration** `gphhapmejobijbbhgpjhcjognlahblep`: installed by Fedora's `fedora-chromium-config-gnome`
  package; it only talks to extensions.gnome.org. Left alone (the package would add it back).
- **Mullvad**: its browser extension is for Firefox and Mullvad Browser only. With the Mullvad app connected, check
  leaks at <https://mullvad.net/check>.
- **Playwright extension, Browser MCP, Chrome DevTools MCP**: they give an agent the whole logged-in profile,
  duplicating Claude in Chrome; the `playwright-extension` check warns on the Playwright one.
- **Dark Reader, Consent-O-Matic, ClearURLs**: all-sites access for what Chrome's dark scheme and uBOL's annoyance and
  URL-tracking lists already cover (Consent-O-Matic has not been updated since 2024).

Sources: the Chrome Web Store listings; [MV2 deprecation
timeline](https://developer.chrome.com/docs/extensions/develop/migrate/mv2-deprecation-timeline); [uBOL
FAQ](https://github.com/uBlockOrigin/uBOL-home/wiki/Frequently-asked-questions-(FAQ)); [Privacy Badger
FAQ](https://privacybadger.org/); [Claude in
Chrome](https://support.claude.com/en/articles/12012173-get-started-with-claude-in-chrome); [Mullvad browser
extension](https://mullvad.net/en/help/mullvad-browser-extension). Chrome policy facts: [Linux quick
start](https://www.chromium.org/administrators/linux-quick-start/), [Mac quick
start](https://www.chromium.org/administrators/mac-quick-start/), [policy
precedence](https://support.google.com/chrome/a/answer/9037717), [external
extensions](https://developer.chrome.com/docs/extensions/how-to/distribute/install-extensions), and the policy
definitions under `components/policy/resources/templates/policy_definitions` in the Chromium source.

## Agents and the browser

Two tools, split by whose accounts are involved. `make verify CHUNK=agents` checks both, with six smoke checks:
`browser-cli`, `claude-in-chrome-default`, `chrome-native-hosts`, `chrome-debug-port`, `playwright-extension` and
`agents-chrome-profile`.

### playwright-cli: public pages, localhost and test accounts

Every agent (Claude, Codex, agy) gets `playwright-cli` (npm `@playwright/cli`, Apache-2.0) from the agents chunk
(`roles/claude/tasks/browser.yml`, `agents_browser_cli_enabled`). It drives the installed Google Chrome headless, a
fresh profile per session (in memory; on macOS a throwaway folder removed at `close`), and never downloads a
browser. Use it only for public pages, local servers and
dedicated test or low-value accounts, never the owner's real accounts.

- **Install**: the pin in `roles/claude/files/browser-cli/` goes into a private prefix,
  `~/.config/laptop-setup/playwright-cli` (not on `PATH`; Claude sessions cannot write there), with `npm ci` from the
  committed lock, lifecycle scripts off, after the registry's `dist.integrity` for `@playwright/cli`, `playwright` and
  `playwright-core` matches the lock. It is not in the daily updater; versions move only by a reviewed pin bump (edit
  `package.json`, run `npm install --package-lock-only --ignore-scripts --prefix roles/claude/files/browser-cli`, review
  the three archive URLs and integrity values, run `scripts/test-browser-cli.py`). Not installed when Google Chrome is
  missing (`browser-cli` then reads "not applicable"). A registry integrity that differs from the lock stops the apply;
  a network or npm error only warns. Either way the wrapper is removed first and
  `~/.config/laptop-setup/playwright-cli/INSTALL-INCOMPLETE` stays until an install succeeds, so an older install is
  never left wired, and `browser-cli` fails until then; the next apply installs again while the marker is there.
- The role checks the managed header before replacing or removing `~/.local/bin/playwright-cli`. A different
  launcher stays in place. Move it aside before enabling the managed tool.
- **The wrapper**, `~/.local/bin/playwright-cli`, is the only one on `PATH` (`roles/claude/templates/playwright-cli-wrapper.js.j2`):
  - It parses the arguments once with the package's own parser, checks and rewrites the parsed result, and hands it to
    the package's `program()`, so nothing is parsed twice; `--` is refused. Since it calls those internals, it runs
    only the `@playwright/cli` and `playwright-core` versions of the reviewed lock and refuses any other copy
    (Codex and agy sessions can write the private prefix).
  - It pins the configuration: `PWTEST_CLI_GLOBAL_CONFIG` points at the prefix, so `~/.playwright/cli.config.json` is
    never read, and `open` always gets `--config` for the same file (on macOS a per-session copy that differs only in
    `cdpEndpoint`, below), so a repository's `.playwright/cli.config.json` is
    not either; it refuses to run at all below a directory holding `.playwright/cli.config.json`. The managed file
    sets the keys that would reach another browser explicitly: Chrome by its installed path, headless, the Chromium
    sandbox on, and `null` (which overrides; only an absent key does not) for `userDataDir`, `cdpEndpoint`,
    `remoteEndpoint`, `initScript` and `initPage`. `executablePath` cannot be `null` (validation rejects it), so it names
    the installed Chrome.
  - macOS: Chrome the package starts would be a child of the agent's tmux, and tccd then charges tmux for Chrome
    touching its app bundle (an App Management pop-up, "tmux was prevented from modifying apps"). So on `open` the
    wrapper starts Chrome through `open -na` (its own responsible process, as `chrome-agents` does) with
    `--remote-debugging-port=0`, the flags the package's launcher would add (no extensions, mock keychain, no sync or
    background traffic; headless unless `--headed`), `--disable-features=MacAppCodeSignClone` (Chrome otherwise copies
    its app into `$TMPDIR/../X/com.google.Chrome.code_sign_clone/` at launch, and a Chrome ended by a signal leaves that
    copy behind, about 1.5 GB of disk per Chrome version) and a user data dir under the agent's scratch directory
    (`chrome/<session>/data`, removed at `close`; `--persistent` and `--profile` use their profile directory and keep
    it, and a profile another session has open is refused). It reads the port Chrome writes to `DevToolsActivePort`
    and hands the package `chrome/<session>/config.json`, a copy of the managed config whose only difference is
    `cdpEndpoint`. `close`, `delete-data`, a failed `open` and the next `open` of the session end that Chrome (only
    processes of the installed Chrome on that directory; SIGTERM, then SIGKILL). Chrome that outlives a killed daemon
    stays until then. The port is loopback TCP: any local process or user can reach it,
    unauthenticated, while the session is open, which the package's own private Unix sockets do not allow; use test
    accounts only, as above. `attach` stays refused.
    The package's one-hour idle close does not apply to a Chrome it only attached to, so on macOS always `close`
    the session; a forgotten one stays until the next `open` or `close` of that session name.
  - It drops every `PLAYWRIGHT_*` and `PW*` variable (they override every config file; `PLAYWRIGHT_MCP_CDP_ENDPOINT`
    would attach to any browser; `PLAYWRIGHT_CLI_SESSION` is kept only as a session name, below) and `NODE_OPTIONS`;
    sets `NO_UPDATE_NOTIFIER=1` (otherwise it runs `npm view` daily) and umask 077.
  - It refuses `attach` (the user's Chrome, a CDP port or an extension), `show --port`/`--host` (the dashboard on the
    network), `close-all` and `kill-all` (other agents' sessions), `install`, `install-browser`, `--config`, and any
    `--browser` but `chrome` (`chromium` and `chrome-for-testing` turn the sandbox off on Linux), and `run-code`
    (Playwright code can launch or attach to any browser; `eval` runs JavaScript in the page).
  - Each agent gets a scratch directory, `~/.cache/playwright-cli/agents/<id>` (the id comes from the nearest agent
    among the calling processes: a `claude` process's session id, a `codex` process's thread id, else that agent's
    process id, as for agy, so a delegate started from a Claude session does not borrow its id; with no agent above,
    the nearest process that is not a shell or `timeout`). Every file name is kept
    there, relative names placed under it and anything resolving outside it (symlinks followed) refused: `--filename`
    (screenshot, pdf, snapshot, eval, find, request and response bodies) and `video-start` under `output/`, where
    snapshots also land; `--profile` under `profiles/` (a bare `--persistent` gets `profiles/<session>`);
    `state-save` and `state-load` under `state/`; `upload` and `drop --path` only from `uploads/` (copy files there
    first), never from `state/` or `profiles/`, which hold logins a page could ask for. Each of these directories, and
    the tree above them up to `~/.cache/playwright-cli`, must be a real directory owned by the user, not a symlink, and
    is kept at mode 0700.
  - Sessions are the agent's own: without `-s` the session is `agent-<id>`, and `-s=docs` (or
    `PLAYWRIGHT_CLI_SESSION`) becomes `agent-<id>-docs`, so two agents using the same name do not stop each other's
    browser. Subagents of one Claude session share its id, so `open` of a session that is already running is refused
    (the package would stop and restart it): open another with `-s=<task>`, as the baseline tells subagents to; to
    end one's own, `-s=<name> close`, or, if that hangs, `pgrep -af "cliDaemon.js <session>"` and `kill` the one PID whose
    session name is exactly that (the default name is a prefix of the subagents' sessions; the background guard refuses
    `pkill -f`). Names are 1-64 letters, digits, `.`, `_` or `-`.
- **What it does not protect**: the session daemons' sockets (`$XDG_RUNTIME_DIR/playwright/cli` on Linux) take
  commands without authentication, so any process of the same user can drive any session and read its cookies, and
  persistent profiles store cookies with `--password-store=basic` (Linux) or a mock keychain (macOS): effectively
  plaintext. Saved state is plain JSON. Hence test accounts only. The wrapper guards against mistakes and planted
  configuration; any process can still run the private copy directly.
- `browser-cli` runs a headless open and close of `about:blank` through the wrapper, in a session of its own (Linux; on
  macOS it checks the wrapper only, since a Chrome started as a child raises an App Management notice: [macos-prompts.md](macos-prompts.md)).

### Claude in Chrome: the owner's real accounts, by machine

Claude in Chrome acts in a real, signed-in Chrome, in the agents profile only. Whether an agent may use it without
asking is the machine's rule, which `chrome-agents --policy` prints, so the baseline stays the same everywhere:

- **Work machine** (`agents_chrome_ask_first: false`, the default where `agents_chrome_context` is `work`): "work
  profile: use without asking; confirm sends, payments, terms and signatures with the owner first", followed by the
  way in. An agent starts a session itself: `chrome-agents` opens Chrome in the profile, then `agent-start run --pair
  claude/personal --group work --chrome ...` starts Claude with `--chrome`, in auto mode, in detached tmux
  ([agent-start.md](agent-start.md)); agent-start refuses `--chrome` with any other pair, mode or group, and from
  agentd. `cper` itself starts with `--chrome` there (`dotfiles_claude_chrome`; `cper --no-chrome` leaves it
  out), so a session that turns out to need the browser already has the tools, in the launcher's permission mode.
- **Personal machine** (`agents_chrome_ask_first: true`, the default where the context is `personal`): "personal
  profile: ask the owner before using it". The agent asks, the owner runs `cper --chrome` (or `cper2 --chrome`) and
  watches; `agent-start --chrome` refuses there.

Either way, sending, paying, accepting terms and signing wait for the owner's confirmation, and
`claudeInChromeDefaultEnabled` stays `false` (below), so only a session started with `--chrome` loads it (which on a
work machine includes `cper`; delegate runs, agent-getty and the other launchers do not).

- **One agents Chrome profile per machine, matching the machine.** On a work machine (`profile: work`) it is a work
  profile, signed in to your work accounts, so agents can act in the work context (work Slack, Gmail and the like). On
  a personal machine it holds personal accounts only, never a work account. Claude in Chrome is installed there and
  nowhere else. The agents chunk does not create the profile, sign it in or install the extension (Chrome extension
  policy is machine-wide), so these steps are yours. `make chrome-agents-setup` does every part that needs no person
  (installs Claude Code's native host, so no Chrome restart is needed later), prints each profile's state (the name
  on Chrome's profile button, whether Chrome is signed in, account domains, where Claude in Chrome is), opens only
  the pages still needed, and prints the clicks left with the window to do them in; re-run it until it says ready,
  then it prints the Gmail check (`NOOPEN=1` prints the pages instead of opening them):
  1. Work machine: set `agents_chrome_work_domains: [<your work email domain>]` in `config.yml` (it stays private
     there) and run `make apply CHUNK=agents NOKEY=1 NOSUDO=1`; the key part follows with a plain `make apply CHUNK=agents`, which
     is yours to run. Personal machine: nothing to set (`agents_chrome_context`
     defaults to `personal` on `profile: personal`).
  2. Run `chrome-agents`. It opens Chrome in the profile named `Agents` (`agents_chrome_profile_name`), so one you
     already made in Chrome's UI is reused if you rename it to that; with none, Chrome creates the directory `Agents`
     (Chrome may name it "Person N" or "Your Chrome"; renaming it to Agents is optional).
  3. Sign that profile in to Google. Work machine: your work account, then any other work accounts agents may use.
     Personal machine: only the personal accounts you choose to let an agent use; never a work account. Leave Chrome
     Sync off. Standing decision: a work machine's profile may keep the personal Google account that signs in the
     extension. That is intended, not a finding to report; agents use only work accounts for work content, and the
     `agent-start --chrome` prompt says so.
  4. Install Claude in Chrome (`fcoeoabgfenejglbffodgkkbkcdhcgfn`) from the Chrome Web Store in that profile only, and
     remove it from Default and every other profile. Sign the extension in with the same Claude account and
     organization as the session that uses it: `cper --chrome` is the personal Claude account, so on a work machine
     the extension is usually signed in to the personal Claude account while the profile holds work accounts (the
     owner allows that for work data). `cper2` needs its own profile signed in to its account, with the extension
     signed in there.
  5. `make verify CHUNK=agents`: `agents-chrome-profile` should PASS.

  `chrome-agents` takes only URLs and passes Chrome only `--profile-directory` (never `--remote-debugging-port` or
  another flag); if two profiles have the name, it refuses to choose. On Linux it starts Chrome in its own systemd
  scope and returns, so an agent can call it from its shell and Chrome outlives that session; Chrome gets only the
  desktop part of the caller's environment, with what it lacks from the user manager; and with no URL and no terminal
  it opens nothing when the profile is already open. `agents-chrome-profile` only warns: it reads
  `Local State` and each profile's `Preferences` and `Secure Preferences` (account emails, and which profiles have
  Claude in Chrome), never cookies, `Login Data` or tokens, and prints account counts and domains, never an address. It
  warns when the profile is missing or its name is taken twice, when a personal-context profile has an account in
  `agents_chrome_work_domains`, when a work-context profile has none (or the list is empty), and when Claude in Chrome
  is missing there or installed in another profile.
- The first `--chrome` session installs Claude Code's native messaging host and opens a Chrome tab about it; restart
  Chrome once so the extension finds it. `make chrome-agents-setup` installs the host before the extension is added,
  so no restart is needed then.
- **Unattended use.** In auto mode (`agent-start --chrome`) Claude Code's classifier answers for browsing, clicking and
  typing, so no approval waits (checked 2026-12-08); in other modes Claude Code asks per site, and sites approved in
  the extension do not carry over. The seeded `hasCompletedClaudeInChromeOnboarding` skips the one-time intro screen.
- **Sign-ins.** App sessions live in the agents profile. Where IT's Chrome policy allows single sign-on and the Kerberos
  ticket is valid, a signed-out work app usually needs only its SSO or Continue-with-Google button (Atlassian also the
  account email), which agents may do for an app the task needs, never signing up for anything new;
  `agent-start --chrome` says so in the session's prompt. A password, one-time
  code, security key or consent screen is yours: do it once in the agents profile (`chrome-agents URL`).
- `claudeInChromeDefaultEnabled: false` is seeded where absent in the claude.ai homes (`~/.claude/.claude.json`,
  `~/.claude-per2/.claude.json`, and `~/.claude.json`, which a plain `claude`, the desktop app and IDEs use, while the
  default home is `~/.claude`; never the Vertex work home or `claude_extra_config_dirs`), so Claude in Chrome loads
  only in sessions started with `--chrome` and Claude stops offering to turn it on by default (which would also wait in
  agent-getty panes). A value set in `/config` is kept; `claude-in-chrome-default` warns when it is `true`. Only `cper` on a
  machine with `dotfiles_claude_chrome` passes `--chrome` by itself, no other launcher or agent-getty pair does, and
  agent-start passes it only when asked (`--chrome`).
- **The per-machine rule is a convention, not a control.** On a work machine agents use the work profile unattended,
  with the owner's confirmation only for sends, payments, terms and signatures; that confirmation, too, rests on the
  agent following the baseline. On a personal machine nothing but the convention stops an agent: any agent running as
  you can start Chrome and `claude --chrome` itself (`agent-start --chrome` refuses there, but that is a guardrail,
  not a boundary). The extension's relay is account-wide: any session of the Claude account the extension is signed in
  to reaches it, on any machine. On a work machine that account is the personal Claude account, so a personal-account
  session on ANY machine (the personal Mac included, and its agents) can reach the work profile and its work accounts
  while that Chrome runs. A session also loads Claude in Chrome without `--chrome` when its home has
  `claudeInChromeDefaultEnabled: true` (set in `/config`; `claude-in-chrome-default` warns; agent-start passes
  `--no-chrome` to every session not started with `--chrome`, the launchers do not). The only hard switch is a managed `deniedMcpServers`
  policy for Claude in Chrome, which needs root and is not deployed by default.
- `chrome-native-hosts` warns on a native messaging host (it runs outside Chrome's sandbox) added since the last one you accepted,
  other than Claude Code's own (recognized by its manifest: its name, only the Claude extension's origin, and
  `<Claude home>/chrome/chrome-native-host` as its target, which may resolve into Claude's install under
  `~/.local/share/claude`; so Claude updates do not warn), or on one whose target binary or allowed
  extensions changed: the first apply you run (not an automatic one) records every host in
  `~/.config/laptop-setup/native-messaging-hosts.json`; after that an apply holds a new or changed host, warns and
  records nothing until you (never an agent) have reviewed it and run `LAPTOP_BROWSER_HOSTS_ACCEPT=1 make apply
  CHUNK=agents NOKEY=1 NOSUDO=1` (a file recorded before December 2026 holds no extensions until an apply that records). `chrome-debug-port`
  warns when a Chromium-family browser (by exact process name), or on macOS any process started with
  `--remote-debugging-port`, listens on a TCP port (`--remote-debugging-port` hands any local process the
  whole profile); `playwright-extension` when a profile has the Playwright extension (`mmlmfjhmonkocbjadbfplnigmagldckm`).

Not set up, on purpose: the Playwright extension, Browser MCP, Chrome DevTools MCP, a remote-debugging port and agy's
`/browser`. Each hands an agent a whole logged-in profile, and the agents here run without permission prompts.

## Chrome's code-sign clones

macOS Chrome copies its app into `com.google.Chrome.code_sign_clone/code_sign_clone.XXXXXX` in the `X` directory next to
the per-user temp directory (`getconf DARWIN_USER_TEMP_DIR`) at each launch and removes the copy when it quits cleanly.
A Chrome that crashed, was force-quit or was ended by a signal (TERM as well as KILL) leaves it behind. Copies of the
installed version share their blocks with it (APFS clones), but after an update each old copy holds its own, about 1.5
GB per Chrome version; one Mac had 372 of them. The agents' `playwright-cli` Chrome does not make one
(`--disable-features=MacAppCodeSignClone`). For the rest, the agents chunk installs `~/.local/bin/chrome-clone-clean`,
run daily by the LaunchAgent `com.laptop-setup.chrome-clone-clean` (`roles/claude/tasks/agent_tmp.yml`): it removes a
copy only when the copy is older than `_claude_chrome_clone_days` (2), its Chrome version is readable, no running
process names a path in it or runs that Chrome version, and no process has a file open in it (a copy whose version
cannot be read stays). When `ps` or `lsof` fails it removes nothing. It logs each removal to
`~/Library/Logs/chrome-clone-clean.log`.

## Changing it

Edit the variables (public choices in `roles/desktop/defaults/main.yml` with their reason here, private ones in
`config.yml`), quit Chrome, run `make apply CHUNK=chrome` (the `/etc` and `/Library` files need sudo; `NOSUDO=1`
skips them), then `make verify CHUNK=chrome`. `chrome://policy` lists the policies Chrome loaded, with their
level. Turn it all off with `desktop_chrome_manage: false`; undo steps are in
[rollout-recovery.md](rollout-recovery.md).
