# AI Assistant: user manual

## What the app is for

Ask questions about your batches in plain language and get answers, tables and charts back:
"What was varied and how did it perform?", "Which variation gives the best PCE?", "Compare the
PCE by the machine used for the ETL across these batches". The AI works **only with the data
you load in the app**: it looks things up in that data, but it cannot reach NOMAD or the
internet, and it never gets your NOMAD login.

The app is **experimental**. AI answers can be wrong, even when they sound sure. Check every
number that matters, for example in the lookups under the answer (see below) or in the JV, EQE
and MPPT apps.

## Where the data goes

The questions and the loaded data go to the **KIT KI-Toolbox** of the SCC and are processed by
models that run on KIT's own servers; they do not leave KIT. The app offers only these
KIT-hosted models:

| Model | Good for |
|---|---|
| Mistral 4 Small | quick, simple questions |
| DeepSeek V4 Flash (default) | most questions |
| GLM-5.3 Flash | longer, more complex analyses; slower |

The app asks for them by the KI-Toolbox's aliases (`alias.simple-local`, `alias.medium-local`,
`alias.complex-local`). When the SCC replaces the model behind an alias, it is again a
KIT-hosted one; the line under every answer says which model answered.

KIT's rules for AI tools still apply: personal data and high-risk data only with KIT-hosted
models (which is all this app uses); very-high-risk data and export-controlled or otherwise
restricted information not at all.

## How to use it

1. **Model.** Choose one of the three models. If the Oasis has no KI-Toolbox key, a field asks
   for one: create your own at [ki-toolbox.scc.kit.edu](https://ki-toolbox.scc.kit.edu/)
   (*Settings > Account > API key*). A key typed there stays in the memory of this page only and
   is never saved; it is gone when you close the page. Treat it like a password.
2. **Data.** Select one or several batches and click *Load Data*. *Load demo data* loads a small
   made-up batch, without NOMAD. Everything NOMAD holds about the batches is loaded.
3. **Check what the AI gets.** The preview lists the overview tables, the variations and the
   size of the prompt. *Found in NOMAD* (click it to open the table) lists everything NOMAD
   holds about the samples, and for each kind of entry what the AI gets and what not.
   *Show exactly what the AI gets* shows the overview text itself.
4. **Start.** *Start chat with this data*.
   The chat fills the height of the window. Drag the grey bar between the two columns to
   change their widths; the handle in the bottom right corner of the chat (and of the prompt
   preview) changes its height. Charts follow the width of the chat.
5. **Ask.** Type a question and click *Send*, or click one of the suggestions. The answer
   appears while it is being written; charts follow below it. When the AI looked data up for
   the answer, *Data the AI looked up* under it shows each lookup and its result table. You can
   switch the model at any time: the next question goes to the new one, with the conversation
   so far. *New chat* starts over with the same data, *Save chat* downloads the conversation as
   an HTML page with its charts and lookups.

## What is loaded

*Load Data* reads everything NOMAD holds about the selected batches: the batch and sample
entries, what the samples point to (substrates) and every entry that refers to one of the
samples, whatever its kind and whichever upload it is in. The *Found in NOMAD* table in the
preview accounts for all of it. Entries the app has no summary for yet (for example UV-Vis,
XRD or SEM measurements, or processes added in the ELN outside the experiment plan) are listed
there and named to the AI as "not in this dataset", so it does not claim there is no such data.

## What the AI gets: an overview, and lookups

The prompt holds a compact overview, whose size does not grow with the number of samples and
curves:

- **variations**: one row per variation, under the name you gave it in the *Variation* column of
  the experiment Excel (NOMAD keeps it as the sample description; JV-Analysis groups by the
  same names), with its batch, number of samples and recipe. Without names, the recipes are the
  variations (V1, V2, ...).
- **recipes**: samples with identical process parameters. Variations with the same recipe are
  replicates as far as NOMAD knows. `not_done` names the steps a recipe did not get (e.g. a
  reference without the later layers); the other columns are the parameters that differ.
- **jv_by_variation**: per variation and scan direction: number of samples and curves, median
  and best PCE, Voc, Jsc and FF, and the sample and cell of the best curve. Light curves that
  pass JV-Analysis' default filter (PCE < 40 %, 24 % < FF < 89 %, 0.5 V < Voc < 2.5 V, Jsc
  between 0 and 30 mA/cm²), each pixel's best cycle, as JV-Analysis' default shows them;
  `excluded` counts the curves that failed the filter.
- **jv_hysteresis**: per variation, the reverse and forward scans of the same cell paired, and
  the median hysteresis index 100 * (PCE reverse - PCE forward) / PCE reverse.
- **eqe_by_variation**, **mppt_by_variation**: medians of the EQE results and MPP trackings.
- **catalog**: every process parameter as a **feature** with a short id (F1, F2, ...): its role
  (the layer type the step made, e.g. `ETL`, or the step's name when it makes no layer, e.g.
  `Cleaning`), the parameter, the steps it comes from, how many samples have it and its values,
  e.g. `F14 ETL: Tool/GB name, Optivap (27), Angstrom (12)`. The same role and parameter is one
  feature across all loaded batches, wherever the step sits in each plan.

For everything else the AI **looks it up**: it sends the app a small query (which table, which
values, grouped by which features or columns, filtered how), the app computes the result from
the loaded data and gives the table back, and the AI answers from it. That is how it gets single
samples, pixels and cycles, EQE and MPPT measurements, or the PCE grouped by any feature, also
across batches (e.g. by the machine of the ETL). A lookup only reads the loaded tables through
a fixed set of fields; nothing else is reached and nothing the AI writes is run. The AI may
look up three times per question.

Process parameters carry readable names (the column names of the experiment Excel) and the
unit NOMAD stores them in, taken from the NOMAD schema, for example `Annealing time [s]`. This
unit can differ from the Excel column: NOMAD converts the annealing time you enter in minutes
to seconds.

Left out as noise: NOMAD's time stamps of the entries, its lookup flags and method names, the
formulas and names NOMAD derives from other fields (`Ethanol 0.08 milliliter` next to
`Solvent 1 name: Ethanol`), the layer type (it is the role) and values that appear twice. The
*Found in NOMAD* table counts them. Numbers are rounded to four significant digits. Curves
themselves (JV, EQE, MPPT time series) are not sent, only their key numbers.

## Charts

The models cannot run code. When a chart helps, the model describes it (table, chart kind,
columns or features, filters) and this app draws it from the loaded tables; JV charts show the
same curves as the statistics. A chart that names a column that does not exist is not drawn; a
note under the answer says why. The model does not see the charts it asked for.

## Costs and limits of the service

The KIT-hosted models are currently free of charge for KIT members; the KI-Toolbox limits how
many requests one may send in a short time. If it says so, wait a minute.

## Known limits

- The answers are only as good as the model; for longer analyses try GLM-5.3 Flash.
- A role is the layer type as typed in the experiment Excel: "ETL", "ETL+Buffer" and "Electron
  Transport Layer" are different roles, so the same layer may be split over several features
  when batches name it differently. The catalog shows them side by side.
- A process parameter without a name in the Excel template keeps its NOMAD path as its name
  (e.g. `cleaning[0].solvent_2.name`); one without a unit in the schema has none in brackets.
- The chat is not kept: reloading the page starts from scratch. Save it with *Save chat*.
- Process parameters are taken from NOMAD's process entries as they are; a parameter the parser
  did not store is not there (see the root CLAUDE.md on missing evaporation sources).
