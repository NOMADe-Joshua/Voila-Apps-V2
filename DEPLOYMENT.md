# Deploying the app suite to a NOMAD Oasis

By default the apps talk to the peroTF Oasis at KIT
(`https://elnserver.lti.kit.edu`, set in `shared/perotf_utils/config.py`). That
file is the only place the server address and the NOMAD entry type names
appear. A different deployment changes none of the code: everything it needs
lives in one gitignored file, `oasis_local_config.py`, read by `bootstrap.py`
at the top of every notebook.

---

## 1. Check the target Oasis is compatible

The apps assume a NOMAD Oasis that serves the peroTF schema classes
(`peroTF_Batch`, `peroTF_JVmeasurement`, ...) and offers the `voila` NORTH tool.
Confirm both before uploading anything:

```bash
curl -s http://<your-oasis>/nomad-oasis/api/v1/info | python -m json.tool
```

Look for:

| Field | Expected | Why it matters |
|---|---|---|
| `version` | 1.x, `oasis: true` | API shape the apps are written against |
| `plugin_packages` / schema | the package that defines the `peroTF_*` classes | `ENTRY_TYPES` in `shared/perotf_utils/config.py` names them; a different schema means those queries return nothing |
| `north_tools` | includes `voila` | how the apps are launched |

If your Oasis runs a different schema package, `ENTRY_TYPES` in
`shared/perotf_utils/config.py` is the single place to remap the names.

## 2. Upload the repo

Either drag the repo in as a NOMAD upload, or clone it from a NORTH terminal.
Whichever route you take, preserve the directory structure. The layout matters
more than the name: every notebook's cell 0 is

```python
import runpy

_ = runpy.run_path("../../bootstrap.py")
```

which resolves from `apps/<AppName>/` to the repo root. As long as `apps/`,
`shared/` and `bootstrap.py` keep their relative positions, the upload's own
`<slug>-<hash>` folder name is irrelevant. That is the whole point of the
bootstrap, and why no path in this repo names a specific upload.

To clone it, from a NORTH Jupyter terminal (File > New > Terminal), in the
uploads directory you want it to live in:

```bash
git clone https://github.com/NOMADe-Joshua/Voila-Apps-V2.git
```

**Moving over from the old flat repo** (`nomad-perotf-jupyter-voila-scripts`):
notebook URLs change (`apps/<AppName>/...` instead of `<AppName>/...`, and a
few notebooks were renamed), so keep the old upload in place until users have
switched, and point them at the App Dashboard. The usage log now lives at
`shared/perotf_utils/notebook_usage.log`; the old log stays in the old upload.

## 2a. Proxy for the terminal (proxied Oasis only)

If the container has no direct route out, `git clone` fails before it starts.
`oasis_local_config.py` cannot help here: it is applied by `bootstrap.py`,
which runs inside a kernel and lives inside the repo you are trying to clone.
Export the proxy in that shell instead:

```bash
export HTTPS_PROXY=http://proxy.example.org:3128
export HTTP_PROXY=$HTTPS_PROXY
export NO_PROXY=localhost,127.0.0.1
export http_proxy=$HTTP_PROXY https_proxy=$HTTPS_PROXY no_proxy=$NO_PROXY
```

libcurl (used by `git` and `curl`) reads only the lowercase `http_proxy` for
plain HTTP, hence both spellings. These exports last for that terminal session
only, and they do not carry into the Voila kernels that run the apps. That is
what `oasis_local_config.py` (step 3) is for.

## 2b. Who can open it: what NORTH mounts

A NORTH tool (Voila, Jupyter) only sees the uploads it mounted when it started
(nomad-FAIR `routers/north.py`, `start_tool`, checked in v2.0.1):

- only uploads the account is **main author or co-author** of, directly or via a
  co-author group. Sharing as **reviewer** (read access) is not enough;
- only **unpublished** uploads. Once the upload is published, no tool mounts it;
- the list is fixed when the tool starts. After the upload was shared with an
  account, that account has to **stop the tool once** and launch it again.

The mount folder is `projects/<upload id>/` since NOMAD 2.0.2. Up to 2.0.1 it was
`uploads/<slugified upload name>-<upload id>/` (`uploads/<upload id>/` for an upload
without a name). `perotf_utils.north` accepts both and reads the path from the working
directory, so the name does not matter. The 2.0.2 rename is not in the release notes
(nomad-FAIR `nomad/north/__init__.py::get_upload_dir_name`); an app version without
this support builds dashboard links like `.../render/uploads/Voila-Apps-V2/...`, which
answer 404.

What it looks like when the upload is not mounted: *Launch* on a file of the
upload opens Voila's general file list instead of the notebook (NOMAD finds no
mount folder for it), and the next click on a running tool says "The upload ...
is not mounted. You need to stop the tool before relaunching it". Stopping and
launching again ends in the same loop until the account is a co-author.

## 3. Create `oasis_local_config.py` (admin accounts, and overrides if needed)

Create it at the repo root of the upload, next to `bootstrap.py`. It is
gitignored (same pattern as `secrets.py`) because it describes one deployment,
not the repo.

Every uppercase string assignment in it is exported as an environment variable
of the same name before `perotf_utils` is imported or installed. Anything
already set at the container level wins; this file never overwrites it. No
proxy is applied unless this file (or the container) sets one.

```python
# --- Which Oasis the apps talk to ---
PEROTF_URL_BASE = "https://nomad.example.org"
PEROTF_API_ENDPOINT = "/nomad-oasis/api/v1"

# --- Who sees the Administration group (NOMAD usernames) ---
PEROTF_ADMIN_USERS = "admin.account,second.admin"

# --- AI Assistant (leave empty until a service account key exists; users type their own) ---
PEROTF_KIT_TOOLBOX_API_KEY = ""

# --- Outbound network (only if the container needs a proxy) ---
HTTP_PROXY = "http://proxy.example.org:3128"
HTTPS_PROXY = "http://proxy.example.org:3128"
NO_PROXY = "localhost,127.0.0.1"
```

### What each variable does

| Variable | Needed when | Notes |
|---|---|---|
| `PEROTF_URL_BASE` | the apps should talk to another Oasis | Read by `shared/perotf_utils/config.py`. No trailing slash. |
| `PEROTF_API_ENDPOINT` | the API is not at `/nomad-oasis/api/v1` | |
| `PEROTF_GUI_ENDPOINT` | the GUI is not at `/nomad-oasis/gui` | Used for links to entries (JV app, Excel creator). |
| `PEROTF_NORTH_ENDPOINT` | NORTH is not at `/nomad-oasis/north` | Used by the App Dashboard's links. |
| `PEROTF_ADMIN_USERS` | always, if anyone should see the Administration group | Comma-separated NOMAD usernames; only they see the Administration group of the dashboard (Usage Log, Reprocess Uploads, Group Management, Samples Dashboard) and the Usage Log data. There is no default (the account names are kept out of the repo): without it, nobody sees the group. |
| `PEROTF_DASHBOARD_HIDE_APPS` | some apps should not appear on this Oasis's dashboard | Comma-separated app folder names or card names (case and spaces ignored). Hidden apps stay in the upload and can still be opened directly. |
| `PEROTF_DASHBOARD_SHOW_APPS` | only a few apps should appear | Same format; when set, only these cards are shown (a hidden one stays hidden). The Administration group stays hidden for non-admins either way. |
| `PEROTF_DASHBOARD_GROUP_ORDER` | the dashboard groups should come in another order | Group names to list first, e.g. `Utilities & Calculators, Device Characterization`; the others follow in their usual order. |
| `PEROTF_KIT_TOOLBOX_API_KEY` | the AI Assistant should work without each user typing in their own key | Key of the KIT KI-Toolbox (`https://ki-toolbox.scc.kit.edu/api/v1`). Only a service account's key belongs here: the SCC requires one for a permanent service (created by the ITB, activated via ki-toolbox@scc.kit.edu), and everyone with access to the upload can read this file. Never a personal key. |
| `PEROTF_KIT_TOOLBOX_URL` | the AI Assistant should use another KIT endpoint | For example the LiteLLM route `https://litellm.scc.kit.edu`, whose keys can have their own budget and expiry date. Only https addresses at kit.edu are accepted. |
| `HTTP_PROXY`, `HTTPS_PROXY` | the container has no direct outbound route | Applied *before* `pip install shared/` runs, because pip may fetch `hatchling` from PyPI to build it. |
| `NO_PROXY` | whenever a proxy is set | Hosts reached *without* the proxy. Defaults to `localhost,127.0.0.1`. Only add the Oasis host if a direct call to it actually works from the container. |

### Ordering, and why it is not cosmetic

`bootstrap.py` applies the environment, then the proxy, then installs
`shared/`. Both halves of that order are load-bearing:

- `perotf_utils.config` reads `PEROTF_URL_BASE` **at import time**, so
  setting it after any app import has no effect.
- `pip install <local dir>` is not an offline operation unless `hatchling` is
  already installed. On a proxied Oasis, a bootstrap that installs before
  setting the proxy fails.

## 4. Launch and verify

Launch the `voila` NORTH tool against `apps/App_dashboard/app_dashboard.ipynb`
first; it exercises the NORTH URL construction and links every app.

Run this in a fresh kernel from any `apps/<AppName>/` folder to confirm the
environment before debugging anything else:

```python
import runpy

_ = runpy.run_path("../../bootstrap.py")

import os
from perotf_utils.config import API_ENDPOINT, URL_BASE

print("URL_BASE    :", URL_BASE)
print("API_ENDPOINT:", API_ENDPOINT)
print("proxy       :", os.environ.get("HTTPS_PROXY"))

import requests

print("info        :", requests.get(f"{URL_BASE}{API_ENDPOINT}/info", timeout=30).status_code)
```

A `200` from the `/info` call proves the URL and any proxy settings are
correct together.

Checklist for the dashboard itself:

- [ ] Dashboard renders with your username in the header
- [ ] App cards point at `<URL_BASE>/nomad-oasis/north/...`
- [ ] Clicking a card opens that app's Voila instance
- [ ] An API app (e.g. JV Analysis) can authenticate and list batches

## 5. Local development

The same variables apply. Export them in your shell instead of using
`oasis_local_config.py`:

```bash
export PEROTF_URL_BASE=https://elnserver.lti.kit.edu
export NOMAD_CLIENT_ACCESS_TOKEN=<your token>
```

See `README.md` for the local install.

## 6. Git cheat sheet for the NORTH terminal

```bash
git clone https://github.com/NOMADe-Joshua/Voila-Apps-V2.git
cd Voila-Apps-V2
git branch -a                    # every branch, including remote ones
git checkout <branch-name>       # switch
git pull                         # update
git fetch origin && git status   # see if you are behind without changing anything
```

Running a notebook in Jupyter writes its output cells back into the `.ipynb`,
so git reports it as modified and refuses to switch branches. Those outputs are
exhaust; look first, then discard them:

```bash
git status
git restore <notebook>.ipynb     # one file
git restore .                    # every modified tracked file
```

`git restore` does not touch untracked or ignored files, so
`oasis_local_config.py` and `secrets.py` are never at risk.

## 7. How dependencies get installed

Nothing on the Oasis runs `pip install` by hand. `bootstrap.py` does all of it
from cell 0, in this order:

1. **`shared/`**: the `perotf_utils` library every app imports. A failure here
   is fatal and raises, because no app works without it.
2. **The app's own directory**, when it has a `pyproject.toml`. The cwd is the
   notebook's own folder, so this installs exactly the app being launched,
   along with everything in its `dependencies` list.

Step 2 is why `apps/<App>/pyproject.toml` is worth keeping accurate: it is the
only thing that installs an app's third-party requirements.

An app that reuses another app's modules lists it under `[tool.perotf]
uses-apps` (e.g. `uses-apps = ["Excel_creator"]`). Bootstrap makes that
folder importable but does not install the other app's dependencies, so the
calling app's own `dependencies` must cover them (e.g. `openpyxl`). Both apps
must be in the same upload, which is automatic when the whole repo is uploaded.

**It runs once per container, not once per launch.** On success bootstrap
writes a marker into the temp directory, keyed on the app's path and the
contents of its `pyproject.toml`. Editing the dependency list changes the key,
so the next launch reinstalls. The same holds for `shared/` itself: its marker is keyed
on the contents of `shared/pyproject.toml` and every Python file in it, so a
changed `perotf_utils` reinstalls once and an unchanged one starts without pip.
Every pip run has a network timeout (10 s, one retry) and an overall limit of
600 s, so an unreachable proxy or index cannot hold an app start for minutes.

**A failed app install is a warning, not an error.** Most apps need nothing
beyond what the NORTH image already provides, so pip failing here (no network)
must not take down an app that would otherwise run fine. Only the `shared/`
install is fatal.

### Import-time banners

Bootstrap also stops libraries printing into the app's UI while they are being
imported (some packages greet stdout with a multi-line banner, which under
Voila appears above the app and reads as an error). It replaces
`builtins.__import__` for the rest of the kernel's life, redirecting stdout for
each outermost import only; stderr and runtime output are untouched, and the
suppressed text is logged at debug level. To get that output back while
debugging an import:

```python
import os

os.environ["PEROTF_KEEP_IMPORT_OUTPUT"] = "1"  # before cell 0 runs
```
