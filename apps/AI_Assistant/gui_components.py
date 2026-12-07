"""Widgets of the AI Assistant: model, data selection and preview on the left, the chat on the
right. All ipywidgets code of the app lives here.

Order of a session: choose a model, load batches (or the demo data), look at the preview of
exactly what the AI will get, start the chat, then ask. Loading other data ends the chat; another
model can be chosen at any time and answers the next question.
"""

import atexit
import html
import logging
import time
from datetime import datetime

import data_manager
import ipywidgets as widgets
import llm_backends
import mistune
import plot_manager
import plotly.graph_objects as go
import query_manager
from IPython.display import HTML, display

from perotf_utils.batch_selection import create_batch_selection
from perotf_utils.downloads import start_download

logger = logging.getLogger(__name__)

# The chat bubble is re-rendered at most this often while an answer streams in.
STREAM_REFRESH_S = 0.25
# Characters per token, to estimate the prompt size in the preview.
CHARS_PER_TOKEN = 3.5

# What each model is good for, shown next to its name (ZML guide: simple, medium, complex).
MODEL_HINTS = {
    "alias.simple-local": "fast, simple questions",
    "alias.medium-local": "balanced",
    "alias.complex-local": "complex analyses, slower",
}

SUGGESTIONS = [
    "Summarize these batches: what was varied and how did it perform?",
    "Which variation gives the best PCE, and how sure is that?",
    "Plot the PCE per variation as a box plot.",
    "Is there hysteresis between forward and reverse scans?",
]

KIT_NOTE = (
    "<b>The data stays at KIT.</b> Questions and the loaded tables go to the KIT KI-Toolbox and "
    "are processed by models running on the SCC's servers. The models cannot run code; charts "
    "are drawn by this app from the loaded tables."
)

STYLE = """
<style>
.ai-header {background: linear-gradient(90deg, #00876c, #3a7fc1); color: #fff;
  padding: 14px 18px; border-radius: 10px; margin-bottom: 10px;}
.ai-header h2 {margin: 0; font-size: 1.45em; color: #fff;}
.ai-header p {margin: 4px 0 0; opacity: .92;}
.ai-panel {border: 1px solid #dde3ea; border-radius: 10px; padding: 10px 12px;
  background: #fafbfc;}
.ai-step {font-weight: 600; color: #1f2937; margin: 10px 0 4px;}
.ai-kit-note {font-size: .88em; line-height: 1.4; padding: 8px 10px; border-radius: 8px;
  background: #e8f6f0; border-left: 4px solid #00876c;}
/* The left panel scrolls on its own, so the chat stays in view on a smaller screen. */
.ai-left {max-height: calc(100vh - 150px); overflow-y: auto;}
.ai-left > * {flex-shrink: 0;}
.ai-splitter {cursor: col-resize; border-radius: 4px; background: #eef1f4;}
.ai-splitter:hover, .ai-splitter.ai-dragging {background: #b9c6d4;}
/* The chat fills the height of the screen; the corner handle makes it taller or shorter. */
.ai-chat-log {border: 1px solid #dde3ea; border-radius: 10px; background: #fff;
  padding: 8px 10px; height: calc(100vh - 380px); min-height: 360px; resize: vertical;}
/* The log is a flex column of fixed height: without this, its entries shrink to fit it
   (charts and buttons down to zero height) instead of the log scrolling. */
.ai-chat-log > * {flex-shrink: 0;}
.ai-bubble {padding: 9px 13px; border-radius: 12px; margin: 5px 0; line-height: 1.45;
  width: fit-content; max-width: 94%; overflow-x: auto;}
.ai-user {background: #e3f0fb; margin-left: auto;}
.ai-assistant {background: #f3f4f6;}
.ai-info {background: none; color: #4b5563; font-size: .88em; font-style: italic;}
.ai-error {background: #fdecea; color: #8a1c13;}
.ai-bubble table {border-collapse: collapse; margin: 6px 0;}
.ai-bubble th, .ai-bubble td {border: 1px solid #cfd6de; padding: 2px 7px;}
.ai-bubble pre {background: #1f2933; color: #f5f7fa; padding: 8px; border-radius: 6px;
  overflow-x: auto;}
.ai-bubble p {margin: 4px 0;}
.ai-meta {font-size: .8em; color: #6b7280; line-height: 1.35; display: inline-block;}
.ai-note {font-size: .85em; color: #92400e; line-height: 1.35; display: inline-block;}
.ai-panel table {line-height: 1.3;}
.ai-coverage {margin-top: 6px; font-size: .85em; line-height: 1.35;}
.ai-coverage summary {cursor: pointer; color: #1f2937;}
.ai-coverage table {border-collapse: collapse; margin-top: 4px; font-size: .92em;}
.ai-coverage th, .ai-coverage td {border: 1px solid #e5e7eb; padding: 2px 4px;
  vertical-align: top; text-align: left;}
.ai-lookups {font-size: .85em; margin: 4px 0; max-width: 94%;}
.ai-lookups summary {cursor: pointer; color: #1f2937;}
.ai-lookup {margin: 6px 0 10px; overflow-x: auto;}
.ai-lookup code {display: block; white-space: pre-wrap; color: #4b5563; margin-bottom: 3px;}
.ai-lookup table {border-collapse: collapse;}
.ai-lookup th, .ai-lookup td {border: 1px solid #e5e7eb; padding: 2px 6px; text-align: left;}
.ai-preview pre {height: 320px; min-height: 120px; resize: vertical; overflow: auto;
  font-size: .78em; background: #fff; border: 1px solid #e5e7eb; padding: 6px;
  white-space: pre; line-height: 1.3;}
</style>
"""

# Runs once in the browser: the splitter between the panels, and charts that follow the width
# of the chat (a plotly chart draws at its first width and does not follow its container).
LAYOUT_SCRIPT = """
<script>
(function () {
  function fit(root) {
    if (!window.Plotly || !root) return;
    root.querySelectorAll('.js-plotly-plot').forEach(function (plot) {
      try { window.Plotly.Plots.resize(plot); } catch (error) {}
    });
  }
  window.aiAssistantFitCharts = function () { fit(document.querySelector('.ai-chat-log')); };
  function setup(tries) {
    var split = document.querySelector('.ai-splitter');
    var left = document.querySelector('.ai-left');
    var log = document.querySelector('.ai-chat-log');
    if (!split || !left || !log) {
      if (tries < 150) setTimeout(function () { setup(tries + 1); }, 200);
      return;
    }
    if (split.dataset.aiReady) return;
    split.dataset.aiReady = '1';
    split.addEventListener('mousedown', function (event) {
      event.preventDefault();
      var startX = event.clientX, startWidth = left.getBoundingClientRect().width;
      split.classList.add('ai-dragging');
      document.body.style.userSelect = 'none';
      function move(e) {
        var width = Math.max(280, Math.min(startWidth + e.clientX - startX,
                                           window.innerWidth * 0.6));
        left.style.width = left.style.minWidth = left.style.maxWidth = width + 'px';
      }
      function up() {
        split.classList.remove('ai-dragging');
        document.body.style.userSelect = '';
        document.removeEventListener('mousemove', move);
        document.removeEventListener('mouseup', up);
      }
      document.addEventListener('mousemove', move);
      document.addEventListener('mouseup', up);
    });
    var pending = null;
    if (window.ResizeObserver) {
      new ResizeObserver(function () {
        clearTimeout(pending);
        pending = setTimeout(function () { fit(log); }, 100);
      }).observe(log);
    }
  }
  setup(0);
})();
</script>
"""

# After new chat entries: scroll to the end, and fit charts once they have been drawn.
APPEND_SCRIPT = """
<script>
(function () {
  function settle() {
    if (window.aiAssistantFitCharts) window.aiAssistantFitCharts();
    document.querySelectorAll('.ai-chat-log').forEach(function (log) {
      log.scrollTop = log.scrollHeight;
    });
  }
  settle();
  [300, 1500].forEach(function (delay) { setTimeout(settle, delay); });
})();
</script>
"""


class _ChatRenderer(mistune.HTMLRenderer):
    """Markdown to HTML for the chat: raw HTML is escaped, images are not loaded (an image URL
    could carry data out of the page) and links open in a new tab."""

    def image(self, text, url, title=None):
        return f'<span class="ai-meta">[image not shown: {self.safe_url(url)}]</span>'

    def link(self, text, url, title=None):
        href = self.safe_url(url)
        return f'<a href="{href}" target="_blank" rel="noopener noreferrer">{text}</a>'


_MARKDOWN = mistune.create_markdown(
    renderer=_ChatRenderer(escape=True), plugins=["table", "strikethrough"]
)


def render_markdown(text: str) -> str:
    """Safe HTML of an AI answer written in Markdown."""
    return _MARKDOWN(text or "")


def _bubble(kind: str, inner_html: str) -> str:
    return f'<div class="ai-bubble ai-{kind}">{inner_html}</div>'


def model_label(model_id: str) -> str:
    """Name of a model with what it is good for, e.g. 'DeepSeek V4 Flash (balanced)'."""
    name = llm_backends.MODELS.get(model_id, model_id)
    hint = MODEL_HINTS.get(model_id)
    return f"{name} ({hint})" if hint else name


def answered_by(model_id: str, served_by: str | None) -> str:
    """Which model answered: the chosen one, plus the id the service reports when it says more."""
    name = llm_backends.MODELS.get(model_id, model_id)
    if served_by and served_by != model_id:
        return f"Answered by {name} (reported by the KI-Toolbox as {served_by})"
    return f"Answered by {name} ({model_id})"


def coverage_html(dataset) -> str:
    """What NOMAD holds about the samples and what of it the AI gets, as a folded table."""
    rows = dataset.coverage
    if not rows:
        return ""
    total = sum(row["entries"] for row in rows)
    left_out = [row["group"] for row in rows if row.get("missing")]
    summary = f"Found in NOMAD: {total} entries. " + (
        f"Not sent: {html.escape(', '.join(left_out))}."
        if left_out
        else "All of it is sent (curves as key numbers)."
    )
    body = "".join(
        f"<tr><td>{html.escape(row['group'])}</td><td style='text-align:right'>{row['entries']}"
        f"</td><td style='text-align:right'>{row['fields']}</td><td>{html.escape(row['sent'])}</td>"
        f"<td>{html.escape(row['not_sent'])}</td></tr>"
        for row in rows
    )
    return (
        f"<details class='ai-coverage'><summary>{summary}</summary><table>"
        "<tr><th>found</th><th>entries</th><th>fields</th><th>sent to the AI</th>"
        f"<th>not sent</th></tr>{body}</table></details>"
    )


def preview_html(dataset) -> str:
    """Short summary of a loaded dataset, what of NOMAD's data it holds and the prompt size."""
    counts = dataset.row_counts()
    text = dataset.context_text(llm_backends.CONTEXT_CHARS)
    rows = "".join(
        f"<tr><td>{html.escape(name)}</td><td style='text-align:right'>{count}</td></tr>"
        for name, count in counts.items()
    )
    batches = ", ".join(html.escape(b) for b in dataset.batch_ids)
    demo = " <b>(demo data)</b>" if dataset.demo else ""
    variations = max(dataset.variation_count, 1)
    cut = (
        " <span class='ai-note'>Part of the data does not fit into the prompt "
        "(see the text).</span>"
        if data_manager.CUT_MARK in text or data_manager.LEFT_OUT_MARK in text
        else ""
    )
    return (
        f"<div><b>Batches:</b> {batches}{demo}<br><b>Samples:</b> {len(dataset.samples)} in "
        f"{variations} variation{'s' if variations > 1 else ''}</div>"
        f"<table style='margin:4px 0'><tr><th>table</th><th>rows</th></tr>{rows}</table>"
        f"<div class='ai-meta'>Prompt: about {len(text) / CHARS_PER_TOKEN / 1000:.0f}k tokens "
        f"({len(text):,} characters).</div>{cut}{coverage_html(dataset)}"
    )


def lookups_html(lookups) -> str:
    """The lookups behind an answer, folded: each query and its result table or error."""
    if not lookups:
        return ""
    parts = []
    for entry in lookups:
        query = f"<code>{html.escape(entry.get('query') or '')}</code>"
        if entry.get("table") is not None:
            notes = "; ".join(entry.get("notes") or [])
            note = f"<div class='ai-meta'>{html.escape(notes)}</div>" if notes else ""
            body = entry["table"].to_html(
                index=False, escape=True, float_format=lambda v: f"{v:.4g}", border=0
            )
            parts.append(f"<div class='ai-lookup'>{query}{note}{body}</div>")
        else:
            error = html.escape(entry.get("error") or "")
            parts.append(f"<div class='ai-lookup'>{query}<div class='ai-note'>{error}</div></div>")
    count = len(lookups)
    return (
        f"<details class='ai-lookups'><summary>Data the AI looked up ({count} "
        f"{'lookup' if count == 1 else 'lookups'})</summary>{''.join(parts)}</details>"
    )


def transcript_html(entries, title: str) -> str:
    """The chat as a standalone HTML page (questions, answers and charts), for the download."""
    parts = []
    plotly_loaded = False
    for entry in entries:
        kind = entry["role"]
        body = html.escape(entry["text"]) if kind == "user" else render_markdown(entry["text"])
        parts.append(_bubble(kind, body))
        for figure in entry.get("figures", []):
            parts.append(
                figure.to_html(full_html=False, include_plotlyjs=False if plotly_loaded else "cdn")
            )
            plotly_loaded = True
        if entry.get("lookups"):
            parts.append(entry["lookups"])
        if entry.get("meta"):
            parts.append(f"<div class='ai-meta'>{html.escape(entry['meta'])}</div>")
    style = STYLE.replace("<style>", "").replace("</style>", "")
    return (
        f"<!doctype html><html><head><meta charset='utf-8'><title>{html.escape(title)}</title>"
        f"<style>body{{font-family:sans-serif;max-width:960px;margin:20px auto}}{style}</style>"
        f"</head><body><h2>{html.escape(title)}</h2>{''.join(parts)}</body></html>"
    )


class AssistantApp:
    """The whole app as one widget (`.widget`)."""

    def __init__(self, url, token, demo_fixture_path):
        self.data = data_manager.DataManager(url, token)
        self.demo_fixture_path = demo_fixture_path
        self.backend = None
        self.session_key = ""
        self.transcript: list[dict] = []
        self._build_left(url, token)
        self._build_chat()
        splitter = widgets.HTML(
            "<div title='Drag to change the width of the panels' style='height:100%'></div>",
            layout=widgets.Layout(width="10px", min_width="10px", align_self="stretch"),
        )
        splitter.add_class("ai-splitter")
        layout_js = widgets.Output(layout=widgets.Layout(height="0px"))
        with layout_js:
            display(HTML(LAYOUT_SCRIPT))
        self._root = widgets.VBox(
            [
                widgets.HTML(STYLE),
                widgets.HTML(
                    "<div class='ai-header'><h2>peroTF AI Assistant</h2><p>Ask questions about "
                    "the batches you select. The AI sees only the data you load here, and it "
                    "runs on KIT's own servers.</p></div>"
                ),
                widgets.HBox(
                    [self._left, splitter, self._right],
                    layout=widgets.Layout(width="100%", align_items="flex-start"),
                ),
                layout_js,
            ]
        )
        self._update_key_note()
        self._update_start_button()
        atexit.register(self._close_backend)

    @property
    def widget(self) -> widgets.Widget:
        return self._root

    # ------------------------------------------------------------------ left panel

    def _build_left(self, url, token):
        self.model = widgets.Dropdown(
            options=[(model_label(m), m) for m in llm_backends.MODELS],
            value=llm_backends.DEFAULT_MODEL,
            description="Model",
            layout=widgets.Layout(width="100%", max_width="520px"),
        )
        self.model.observe(self._on_model_changed, names="value")
        self.key_note = widgets.HTML()
        self.key_input = widgets.Password(
            placeholder="KI-Toolbox API key, for this session only",
            description="API key",
            layout=widgets.Layout(width="100%", max_width="520px"),
        )
        self.key_input.observe(self._on_key_typed, names="value")

        data_note = widgets.HTML(
            "<span class='ai-meta'>Everything NOMAD holds about the batches is loaded. The AI "
            "gets an overview and looks up what else it needs; you see every lookup in the "
            "chat.</span>"
        )
        if token:
            try:
                batches = create_batch_selection(url, token, self._on_load_batches)
            except Exception as exc:  # noqa: BLE001 - the app must still start (demo data)
                logger.info("Batch list unavailable: %s", exc)
                batches = widgets.HTML("<p>The batch list could not be loaded from NOMAD.</p>")
        else:
            batches = widgets.HTML(
                "<p class='ai-note'>Not logged in to NOMAD: open the app from the Oasis, or try "
                "the demo data.</p>"
            )
        self.demo_button = widgets.Button(description="Load demo data", icon="flask")
        self.demo_button.on_click(self._on_load_demo)
        self.load_status = widgets.HTML()

        self.preview = widgets.HTML("<span class='ai-meta'>No data loaded yet.</span>")
        self.preview_toggle = widgets.ToggleButton(
            description="Show exactly what the AI gets",
            icon="eye",
            layout=widgets.Layout(width="260px"),
            disabled=True,
        )
        self.preview_text = widgets.HTML()
        self.preview_text.add_class("ai-preview")
        self.preview_toggle.observe(lambda _change: self._update_preview(), names="value")

        self.start_button = widgets.Button(
            description="Start chat with this data",
            icon="comments",
            button_style="success",
            layout=widgets.Layout(width="260px"),
            disabled=True,
        )
        self.start_button.on_click(lambda _button: self._start_chat())

        def step(text):
            return widgets.HTML(f"<div class='ai-step'>{text}</div>")

        self._left = widgets.VBox(
            [
                step("1. Model"),
                widgets.HTML(f"<div class='ai-kit-note'>{KIT_NOTE}</div>"),
                self.model,
                self.key_note,
                self.key_input,
                step("2. Data"),
                data_note,
                batches,
                self.demo_button,
                self.load_status,
                step("3. Check what the AI gets"),
                self.preview,
                self.preview_toggle,
                self.preview_text,
                step("4. Start"),
                self.start_button,
            ],
            # A width that suits the screen; the splitter next to it changes it.
            layout=widgets.Layout(
                width="clamp(340px, 26vw, 560px)", min_width="280px", flex="0 0 auto"
            ),
        )
        self._left.add_class("ai-panel")
        self._left.add_class("ai-left")

    def _api_key(self) -> str:
        return llm_backends.api_key_from_env() or self.session_key.strip()

    def _update_key_note(self):
        configured = llm_backends.api_key_from_env()
        self.key_input.layout.display = "none" if configured else None
        self.key_note.value = (
            "<span class='ai-meta'>KI-Toolbox key: configured on this Oasis.</span>"
            if configured
            else "<span class='ai-note'>No KI-Toolbox key is configured on this Oasis. Enter "
            "yours (ki-toolbox.scc.kit.edu, Settings &gt; Account); it stays in this page's "
            "memory until you close it and is never saved.</span>"
        )

    def _on_key_typed(self, change):
        self.session_key = change["new"] or ""
        self._update_start_button()

    def _on_model_changed(self, change):
        if self.backend is not None:
            self.backend.model = change["new"]
            self._info(f"{llm_backends.MODELS[change['new']]} answers the next question.")

    def _on_load_batches(self, selector):
        batch_ids = list(selector.value)
        if not batch_ids:
            self._set_load_status("Select at least one batch.", error=True)
            return
        self._load(lambda: self.data.load(batch_ids, progress=self._set_load_status))

    def _on_load_demo(self, _button):
        self._load(lambda: self.data.load_offline(self.demo_fixture_path))

    def _load(self, loader):
        self._end_chat("New data loaded: start a new chat.")
        self._set_load_status("Loading ...")
        try:
            dataset = loader()
        except Exception as exc:  # noqa: BLE001 - shown in the app, never a silent failure
            logger.info("Loading failed: %s", exc, exc_info=True)
            self._set_load_status(f"Loading failed: {exc}", error=True)
            return
        entries = sum(row["entries"] for row in dataset.coverage)
        self._set_load_status(
            f"Loaded {len(dataset.samples)} samples from {len(dataset.batch_ids)} batch(es), "
            f"{entries} NOMAD entries."
        )
        self.preview_toggle.disabled = False
        self._update_preview()
        self._update_start_button()

    def _set_load_status(self, message, error=False):
        css = "ai-note" if error else "ai-meta"
        self.load_status.value = f"<span class='{css}'>{html.escape(str(message))}</span>"

    def _update_preview(self):
        dataset = self.data.dataset
        if dataset is None:
            return
        self.preview.value = preview_html(dataset)
        if self.preview_toggle.value:
            text = dataset.context_text(llm_backends.CONTEXT_CHARS)
            self.preview_text.value = f"<pre>{html.escape(text)}</pre>"
        else:
            self.preview_text.value = ""

    def _update_start_button(self):
        self.start_button.disabled = self.data.dataset is None or not self._api_key()

    # ------------------------------------------------------------------ chat

    def _build_chat(self):
        # The height comes from the ai-chat-log CSS (the screen height, user-resizable).
        self.chat_log = widgets.VBox(layout=widgets.Layout(overflow="hidden auto", width="100%"))
        self.chat_log.add_class("ai-chat-log")
        self.suggestion_buttons = []
        for text in SUGGESTIONS:
            button = widgets.Button(
                description=text, tooltip=text, layout=widgets.Layout(width="auto", max_width="49%")
            )
            button.on_click(lambda _b, text=text: self._ask(text))
            self.suggestion_buttons.append(button)
        self.prompt = widgets.Textarea(
            placeholder="Ask about the loaded data ...",
            layout=widgets.Layout(width="100%", height="80px"),
        )
        self.send_button = widgets.Button(
            description="Send", icon="paper-plane", button_style="primary"
        )
        self.send_button.on_click(lambda _button: self._ask(self.prompt.value))
        self.new_chat_button = widgets.Button(description="New chat", icon="refresh")
        self.new_chat_button.on_click(lambda _button: self._start_chat())
        self.export_button = widgets.Button(description="Save chat", icon="download")
        self.export_button.on_click(self._on_export)
        self.chat_status = widgets.HTML()
        # Scripts (scrolling the chat, downloads) run through this Output: Voila drops a bare
        # display() inside a callback.
        self._js_out = widgets.Output(layout=widgets.Layout(height="0px"))
        self._right = widgets.VBox(
            [
                self.chat_log,
                widgets.HBox(self.suggestion_buttons, layout=widgets.Layout(flex_flow="row wrap")),
                self.prompt,
                widgets.HBox([self.send_button, self.new_chat_button, self.export_button]),
                self.chat_status,
                self._js_out,
            ],
            layout=widgets.Layout(flex="1 1 auto", min_width="360px"),
        )
        self._set_chat_enabled(False)
        self._info("Choose a model, load data and start the chat on the left.")

    def _set_chat_enabled(self, enabled: bool):
        for widget in (self.send_button, self.prompt, *self.suggestion_buttons):
            widget.disabled = not enabled
        self.new_chat_button.disabled = self.backend is None
        self.export_button.disabled = not self.transcript

    def _append(self, *items):
        self.chat_log.children = (*self.chat_log.children, *items)
        with self._js_out:
            self._js_out.clear_output(wait=True)
            display(HTML(APPEND_SCRIPT))

    def _info(self, text):
        self._append(widgets.HTML(_bubble("info", html.escape(text))))

    def _close_backend(self):
        if self.backend is not None:
            try:
                self.backend.close()
            except Exception:  # noqa: BLE001 - cleanup must never stop the app
                logger.info("Closing the AI backend failed", exc_info=True)
        self.backend = None

    def _end_chat(self, reason):
        if self.backend is None:
            return
        self._close_backend()
        self._set_chat_enabled(False)
        self._info(reason)

    def _start_chat(self):
        dataset = self.data.dataset
        key = self._api_key()
        if dataset is None or not key:
            return
        self._close_backend()
        try:
            backend = llm_backends.KitToolboxBackend(key, self.model.value)
            backend.start(
                llm_backends.system_prompt(
                    plot_manager.spec_help(dataset.plot_columns()),
                    query_manager.query_help(dataset),
                ),
                dataset.context_text(llm_backends.CONTEXT_CHARS),
            )
        except Exception as exc:  # noqa: BLE001
            message = llm_backends.describe_error(exc, secret=key)
            self._append(widgets.HTML(_bubble("error", html.escape(f"Could not start: {message}"))))
            return
        self.backend = backend
        self.chat_log.children = ()
        self.transcript = []
        self._info(
            f"{llm_backends.MODELS[self.model.value]} on the KIT KI-Toolbox: "
            f"{len(dataset.samples)} samples from {', '.join(dataset.batch_ids)}."
        )
        self._set_chat_enabled(True)

    def _ask(self, question):
        question = (question or "").strip()
        if not question or self.backend is None:
            return
        self.prompt.value = ""
        self._set_chat_enabled(False)
        self.start_button.disabled = True
        self.model.disabled = True
        self._append(widgets.HTML(_bubble("user", html.escape(question))))
        self.transcript.append({"role": "user", "text": question})
        answer = widgets.HTML(_bubble("assistant", "<span class='ai-meta'>...</span>"))
        self._append(answer)
        last = [0.0]

        def on_text(text):
            now = time.monotonic()
            if now - last[0] >= STREAM_REFRESH_S:
                last[0] = now
                shown = plot_manager.streaming_text(text)
                answer.value = _bubble("assistant", render_markdown(shown))

        def on_status(text):
            self.chat_status.value = f"<span class='ai-meta'>{html.escape(text)}</span>"

        dataset = self.data.dataset

        def lookup(text):
            return query_manager.lookup(text, dataset)

        try:
            reply = self.backend.ask(question, on_text, on_status, lookup=lookup)
        except Exception as exc:  # noqa: BLE001 - shown in the chat, never silent
            # The message goes through describe_error, which removes the key from it.
            logger.info("Question failed: %s", type(exc).__name__)
            message = llm_backends.describe_error(exc, secret=self._api_key())
            answer.value = _bubble("error", html.escape(message))
        else:
            self._show_reply(answer, reply)
        finally:
            on_status("")
            self.model.disabled = False
            self._set_chat_enabled(self.backend is not None)
            self._update_start_button()

    def _show_reply(self, answer, reply):
        text, _queries, _query_errors = query_manager.extract_query_specs(reply.text)
        text, specs, errors = plot_manager.extract_plot_specs(text)
        answer.value = _bubble("assistant", render_markdown(text or "*(no text)*"))
        meta = answered_by(self.backend.model, reply.model)
        lookups = lookups_html(reply.lookups)
        entry = {"role": "assistant", "text": text, "figures": [], "meta": meta}
        entry["lookups"] = lookups
        items = []
        dataset = self.data.dataset
        for spec in specs:
            try:
                figure = plot_manager.build_figure(
                    spec, dataset.plot_table(spec.table), labels=dataset.feature_labels
                )
            except plot_manager.PlotSpecError as exc:
                errors.append(f"Chart '{spec.title or spec.kind}' not drawn: {exc}")
                continue
            entry["figures"].append(figure)
            items.append(go.FigureWidget(figure))
        notes = [*reply.notes, *errors]
        if notes:
            items.append(
                widgets.HTML(
                    "<div class='ai-note'>" + "<br>".join(html.escape(n) for n in notes) + "</div>"
                )
            )
        if lookups:
            items.append(widgets.HTML(lookups))
        items.append(widgets.HTML(f"<div class='ai-meta'>{html.escape(meta)}</div>"))
        self._append(*items)
        self.transcript.append(entry)

    def _on_export(self, _button):
        if not self.transcript:
            return
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        page = transcript_html(self.transcript, f"peroTF AI Assistant chat {stamp}")
        start_download(self._js_out, page, f"ai_assistant_chat_{stamp}.html", "text/html")


def create_assistant_ui(url, token, demo_fixture_path) -> widgets.Widget:
    return AssistantApp(url, token, demo_fixture_path).widget
