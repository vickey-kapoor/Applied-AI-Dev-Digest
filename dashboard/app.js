"use strict";

const GATES = {
  G01: ["Requirements", "The change meets its written contract, if it has one"],
  G02: ["Lint, format and types", "No new findings compared with main"],
  G03: ["Tests", "Every test passes on the proposed change"],
  G04: ["Offline evaluation", "Frozen cases pass and no quality measure drops"],
  G05: ["Earlier failures", "Every past failure stays fixed"],
  G06: ["Security", "No leaked secrets or vulnerable packages"],
  G07: ["Review", "Independent code review is complete, with nothing serious open"],
  G08: ["Evidence", "Measurements are comparable and complete"],
};
const AREAS = [
  ["Grounding", "Claims are supported by the cited source"],
  ["Ranking", "Malformed editor replies are refused"],
  ["Deduplication", "Different updates are not merged into one"],
  ["Starvation", "A strong candidate stays in the shortlist"],
  ["Exactly-once delivery", "One send for a selected topic, even after retries"],
  ["Quiet days", "Nothing is sent when nothing qualifies"],
];
const MEASURES = [
  ["candidate_gate_precision", "Picked items that were worth including"],
  ["groundable_relevant_recall", "Worthwhile items picked, when their source has enough text"],
  ["all_relevant_recall", "Worthwhile items picked, out of all of them"],
];
const OUTCOMES = {
  delivered: ["Delivered", "good"],
  quiet: ["Quiet day", ""],
  held: ["Held back", "wait"],
  unconfirmed: ["Unconfirmed", "wait"],
  unsent: ["Not sent", "bad"],
  missing: ["No record", ""],
};
const STATES = { PASS: ["Passed", "good"], FAIL: ["Failed", "bad"], BLOCKED: ["Waiting", "wait"], "N/A": ["Not needed", ""] };
const TITLES = { review: "Daily review", cases: "Frozen cases", history: "Regression history" };

const main = document.getElementById("main");
const dialog = document.getElementById("compare");
const view = { mode: "offline", run: null, suite: "", area: "", find: "", lessons: "" };
let data;

/* Text always goes in through text nodes, so repository content is never read as HTML. */
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  fill(node, props, children);
  return node;
}
function svg(tag, props = {}, ...children) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  fill(node, props, children);
  return node;
}
function fill(node, props, children) {
  for (const [name, value] of Object.entries(props)) {
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (value === true) node.setAttribute(name, "");
    else if (value !== false && value != null) node.setAttribute(name, value);
  }
  node.append(...children.flat().filter((child) => child != null));
}

const chicago = new Intl.DateTimeFormat("sv-SE", { timeZone: "America/Chicago" });
const clock = new Intl.DateTimeFormat("en-US", { timeZone: "America/Chicago", hour: "numeric", minute: "2-digit" });
const dayName = (day, options = { month: "short", day: "numeric" }) =>
  new Date(day + "T12:00Z").toLocaleDateString("en-US", { ...options, timeZone: "UTC" });
const longDay = (day) => dayName(day, { weekday: "short", month: "short", day: "numeric", year: "numeric" });
const percent = (value) => (Number.isFinite(value) ? +(value * 100).toFixed(1) + "%" : "–");
const github = (path) => `https://github.com/${data.repo}/${path}`;
const link = (href, text) => el("a", { href, target: "_blank", rel: "noreferrer" }, text);
const safeLink = (href, text) => (/^https?:\/\//i.test(href || "") ? link(href, text) : text);
const badge = ([text, tone]) => el("span", { class: "badge " + tone }, text);
const tally = (run, state) => Object.values(run.gates).filter((value) => value === state).length;
const runDay = (run) => chicago.format(new Date(run.at));
const change = (run) => (run.pr ? `PR #${run.pr}` : "Manual run");
const count = (number, noun) => `${number} ${noun}${number === 1 ? "" : "s"}`;

function table(caption, heads, rows) {
  return el("div", { class: "scroll", tabindex: "0", role: "region", "aria-label": caption },
    el("table", {},
      el("thead", {}, el("tr", {}, heads.map((head) => el("th", { scope: "col" }, head)))),
      el("tbody", {}, rows.map((cells) => el("tr", {}, cells.map((cell) => el("td", {}, cell)))))));
}
function section(title, note, body) {
  return el("section", { class: "card table" },
    el("div", { class: "head" }, el("h2", {}, title), note && el("p", { class: "soft small" }, note)), body);
}
function choices(label, options, selected, pick) {
  return el("div", { class: "switch", role: "group", "aria-label": label },
    options.map(([value, text]) =>
      el("button", { type: "button", "aria-pressed": String(value === selected), onclick: () => pick(value) }, text)));
}
function dropdown(label, options, selected, pick) {
  return el("select", { "aria-label": label, onchange: (event) => pick(event.target.value) },
    options.map(([value, text]) => el("option", { value, selected: value === selected }, text)));
}

/* Daily review */
function checksByDay() {
  const days = new Map();
  for (const run of data.runs) {
    const day = days.get(runDay(run)) || { day: runDay(run), passed: 0, failed: 0, waiting: 0, runs: 0 };
    day.passed += tally(run, "PASS");
    day.failed += tally(run, "FAIL");
    day.waiting += tally(run, "BLOCKED");
    day.runs += 1;
    days.set(day.day, day);
  }
  return [...days.values()].slice(-14).map((day) => ({ ...day, rate: day.passed / (day.passed + day.failed) }));
}
function lineChart(days, selected) {
  const [left, right, top, bottom] = [56, 618, 16, 156];
  const low = Math.max(0, Math.floor((Math.min(...days.map((day) => day.rate)) * 100 - 1) / 10) * 10);
  const x = (index) => (days.length === 1 ? (left + right) / 2 : left + 12 + (index * (right - left - 24)) / (days.length - 1));
  const y = (rate) => top + ((100 - rate * 100) * (bottom - top)) / (100 - low);
  const cross = svg("line", { class: "cross", y1: top, y2: bottom });
  const tip = el("div", { class: "tip", hidden: true });
  const every = Math.ceil(days.length / 6);
  const chart = svg("svg", { viewBox: "0 0 640 190", role: "img",
    "aria-label": "Share of checks passed per day: " + days.map((day) => `${dayName(day.day)} ${percent(day.rate)}`).join(", ") },
    [100, (100 + low) / 2, low].map((value) => svg("g", {},
      svg("line", { class: "gridline", x1: left, x2: right, y1: y(value / 100), y2: y(value / 100) }),
      svg("text", { x: left - 8, y: y(value / 100) + 4, "text-anchor": "end" }, value + "%"))),
    cross,
    svg("polyline", { class: "line", points: days.map((day, i) => `${x(i)},${y(day.rate)}`).join(" ") }),
    days.map((day, i) => svg("g", {},
      svg("circle", { class: "dot" + (day.day === selected ? " on" : ""), cx: x(i), cy: y(day.rate), r: 4.5 }),
      (days.length - 1 - i) % every === 0 ? svg("text", { x: x(i), y: 182, "text-anchor": "middle" }, dayName(day.day)) : null)));
  const box = el("div", { class: "chart" }, chart, tip);
  const nearest = (event) => {
    const bounds = chart.getBoundingClientRect();
    const at = ((event.clientX - bounds.left) * 640) / bounds.width;
    return days.reduce((best, _, i) => (Math.abs(x(i) - at) < Math.abs(x(best) - at) ? i : best), 0);
  };
  chart.addEventListener("pointermove", (event) => {
    const i = nearest(event);
    cross.setAttribute("x1", x(i));
    cross.setAttribute("x2", x(i));
    cross.style.visibility = "visible";
    tip.hidden = false;
    tip.textContent = `${dayName(days[i].day)}: ${percent(days[i].rate)} · ${days[i].failed} failed · ${count(days[i].runs, "run")}`;
    const place = (x(i) / 640) * box.clientWidth - tip.offsetWidth / 2;
    tip.style.left = Math.max(0, Math.min(place, box.clientWidth - tip.offsetWidth)) + "px";
    tip.style.top = "-14px";
  });
  chart.addEventListener("pointerleave", () => {
    cross.style.visibility = "hidden";
    tip.hidden = true;
  });
  chart.addEventListener("click", (event) => {
    const day = days[nearest(event)].day;
    choose(data.runs.findLast((run) => runDay(run) === day).id);
  });
  return box;
}
function donut(passed, total) {
  const length = 2 * Math.PI * 60;
  const arc = (color, share, offset) => svg("circle", { cx: 69, cy: 69, r: 60, fill: "none", stroke: color, "stroke-width": 14,
    "stroke-dasharray": `${share * length} ${length}`, "stroke-dashoffset": -offset * length });
  return el("div", { class: "ring" },
    svg("svg", { viewBox: "0 0 138 138", "aria-hidden": "true" }, arc("#e0694c", 1, 0), arc("#7043e6", passed / total, 0)),
    el("div", {}, el("b", {}, String(total)), "cases"));
}
function choose(id) {
  view.run = id;
  render();
}
function runOptions() {
  return data.runs.map((run) => [run.id, `${dayName(runDay(run))}, ${clock.format(new Date(run.at))} · ${change(run)}`]).reverse();
}
function offline() {
  if (!data.runs.length) return [el("p", { class: "card" }, "No evaluation runs have been recorded yet.")];
  const index = Math.max(0, data.runs.findIndex((run) => run.id === view.run));
  const run = data.runs[index];
  const days = checksByDay();
  const today = days.find((day) => day.day === runDay(run));
  const scores = Object.values(run.areas);
  const passed = scores.reduce((sum, [good]) => sum + good, 0);
  const total = scores.reduce((sum, [, all]) => sum + all, 0);
  const areaRows = AREAS.map(([name, meaning]) => {
    const score = run.areas[name];
    const state = score ? (score[0] === score[1] ? ["Passed", "good"] : ["Failed", "bad"]) : ["Not scored", ""];
    const why = score ? meaning : `${meaning}. The offline evaluation does not score this${name === "Quiet days" ? "; see Production." : "."}`;
    return [el("div", {}, el("b", {}, name), el("div", { class: "soft" }, why)), score ? score.join(" / ") : "–",
      score ? percent(score[0] / score[1]) : "–", badge(state)];
  });
  const gateRows = Object.entries(GATES).map(([key, [name, meaning]]) =>
    [el("div", {}, el("b", {}, name), el("div", { class: "soft" }, meaning)), badge(STATES[run.gates[key]] || ["Unknown", ""])]);
  const measureRows = MEASURES.map(([key, meaning]) =>
    [meaning, percent(run.selection["regression." + key]), percent(run.selection["holdout." + key])]);
  return [
    el("div", { class: "bar filters" },
      dropdown("Evaluation run", runOptions(), run.id, choose),
      el("button", { type: "button", "aria-label": "Earlier run", disabled: index === 0, onclick: () => choose(data.runs[index - 1].id) }, "‹"),
      el("button", { type: "button", "aria-label": "Later run", disabled: index === data.runs.length - 1, onclick: () => choose(data.runs[index + 1].id) }, "›"),
      run.pr ? link(github(`pull/${run.pr}`), "Open pull request") : null,
      link(github(`actions/runs/${run.run}`), "Open run")),
    el("div", { class: "grid" },
      el("section", { class: "card" },
        el("h2", {}, "Checks passed on proposed changes"),
        el("div", { class: "score" }, percent((today || days.at(-1)).rate),
          el("span", {}, today ? `on ${dayName(today.day)}, across ${count(today.runs, "run")}. ${today.failed} failed, ${today.waiting} waiting.` : "on the latest day")),
        lineChart(days, today?.day),
        el("p", { class: "soft small" }, `Last ${count(days.length, "day")} with runs. Checks still waiting are left out of the rate.`)),
      el("section", { class: "card" },
        el("h2", {}, "Frozen cases in this run"),
        total ? el("div", { class: "donut" }, donut(passed, total),
          el("dl", { class: "pairs" },
            el("dt", { class: "key pass" }, "Passed"), el("dd", {}, String(passed)),
            el("dt", { class: "key fail" }, "Failed"), el("dd", {}, String(total - passed))))
          : el("p", { class: "soft" }, "Not run, because this change only touched documentation."),
        el("dl", { class: "pairs" },
          el("dt", {}, "Tests passed"), el("dd", {}, run.tests[0].toLocaleString("en-US")),
          el("dt", {}, "Tests failed"), el("dd", {}, run.tests[1].toLocaleString("en-US")),
          el("dt", {}, "Code covered by tests"), el("dd", {}, run.coverage == null ? "–" : percent(run.coverage / 100))))),
    section("Evaluation breakdown", "The adversarial cases replayed in this run.", table("Evaluation breakdown", ["Area", "Passed", "Pass rate", "Status"], areaRows)),
    section("Checks on this change", `${change(run)}, ${longDay(runDay(run))}.`, table("Checks on this change", ["Check", "Status"], gateRows)),
    Object.keys(run.selection).length ? section("Selection quality", "How well the automatic filter picks from real past items, before the editor model sees them.",
      table("Selection quality", ["Measure", "Regression set", "Holdout set"], measureRows)) : null,
  ];
}
function calendar() {
  const known = new Map(data.days.map((day) => [day.date, day]));
  const days = [];
  if (!data.days.length) return days;
  const cursor = new Date(data.days[0].date + "T12:00Z");
  const last = data.days.at(-1).date;
  for (let date = data.days[0].date; date <= last; ) {
    days.push(known.get(date) || { date, outcome: "missing" });
    cursor.setUTCDate(cursor.getUTCDate() + 1);
    date = cursor.toISOString().slice(0, 10);
  }
  return days;
}
function reason(day) {
  if (day.outcome === "held") return "Stopped by the pipeline: " + day.reason.replaceAll("_", " ");
  if (day.outcome === "unsent") return day.reason ? "Recorded cause: " + day.reason.replaceAll("_", " ") : "No reason was recorded";
  return day.reason || "";
}
function production() {
  const days = calendar();
  if (!days.length) return [el("p", { class: "card" }, "No daily records yet.")];
  const total = (outcome) => days.filter((day) => day.outcome === outcome).length;
  const quiet = data.days.filter((day) => day.outcome === "quiet");
  const silent = quiet.filter((day) => !day.sent).length;
  const repeats = data.days.length - new Set(data.days.map((day) => day.date)).size;
  const problems = total("held") + total("unsent") + total("unconfirmed");
  const stat = (value, text) => el("section", { class: "card" }, el("b", {}, String(value)), el("span", { class: "soft small" }, text));
  const used = Object.keys(OUTCOMES).filter((outcome) => total(outcome));
  return [
    el("div", { class: "stats" }, stat(total("delivered"), "days delivered"), stat(total("quiet"), total("quiet") === 1 ? "quiet day" : "quiet days"),
      stat(problems, problems === 1 ? "day held back or not sent" : "days held back or not sent"), stat(total("missing"), total("missing") === 1 ? "day with no record" : "days with no record")),
    el("section", { class: "card" },
      el("h2", {}, "Every day"),
      el("p", { class: "soft small" }, `${longDay(days[0].date)} to ${longDay(days.at(-1).date)}`),
      el("ul", { class: "days" }, days.map((day) => {
        const label = `${longDay(day.date)}: ${OUTCOMES[day.outcome][0]}`;
        return el("li", {}, el("span", { class: "day " + day.outcome, title: label, role: "img", "aria-label": label }));
      })),
      el("div", { class: "legend" }, used.map((outcome) =>
        el("span", {}, el("span", { class: "day " + outcome, "aria-hidden": "true" }), OUTCOMES[outcome][0])))),
    section("Delivery checks", "Read from the saved daily records, which do not hold Telegram's own message log.", table("Delivery checks", ["Check", "Result", "Status"], [
      ["Quiet days that sent nothing", `${silent} of ${quiet.length}`, badge(silent === quiet.length ? ["Passed", "good"] : ["Failed", "bad"])],
      ["Dates with more than one record", String(repeats), badge(repeats ? ["Failed", "bad"] : ["Passed", "good"])],
    ])),
    section("Daily records", "Newest first.", table("Daily records", ["Date", "Outcome", "Articles found", "Reason", "Evidence"], [...days].reverse().map((day) => [
      longDay(day.date), badge(OUTCOMES[day.outcome]), day.articles == null ? "–" : String(day.articles), reason(day),
      day.run ? link(github(`actions/runs/${day.run}`), "Open run") : "–"]))),
  ];
}
function review() {
  const isOffline = view.mode === "offline";
  return [
    choices("Results to show", [["offline", "Offline evaluation"], ["production", "Production"]], view.mode, (mode) => { view.mode = mode; render(); }),
    heading(isOffline ? "Each proposed change is tested against frozen cases before it can go live." : "What the digest did each day. At most one topic is sent per day.",
      isOffline && data.runs.length > 1 ? el("button", { type: "button", onclick: () => compare() }, "Compare runs") : null),
    isOffline ? offline() : production(),
  ].flat();
}
function heading(note, action) {
  return el("div", { class: "bar title" }, el("div", {}, el("h1", {}, TITLES[page()]), el("p", { class: "soft" }, note)), action);
}

/* Compare two runs */
function compare(before, after) {
  const at = data.runs.findIndex((run) => run.id === view.run);
  before ??= data.runs[Math.max(0, at - 1)].id;
  after ??= data.runs[at].id;
  const [first, second] = [before, after].map((id) => data.runs.find((run) => run.id === id));
  const rows = Object.entries(GATES).map(([key, [name]]) => [name, badge(STATES[first.gates[key]] || ["Unknown", ""]), badge(STATES[second.gates[key]] || ["Unknown", ""])]);
  for (const [name] of AREAS) if (first.areas[name] || second.areas[name]) rows.push([name, first.areas[name]?.join(" / ") ?? "–", second.areas[name]?.join(" / ") ?? "–"]);
  rows.push(["Tests failed", String(first.tests[1]), String(second.tests[1])]);
  rows.push(["Code covered by tests", ...[first, second].map((run) => (run.coverage == null ? "–" : percent(run.coverage / 100)))]);
  dialog.replaceChildren(
    el("div", { class: "bar" }, el("h2", { id: "compare-title" }, "Compare runs"), el("button", { type: "button", onclick: () => dialog.close() }, "Close")),
    el("label", {}, "First run", dropdown("First run", runOptions(), before, (id) => compare(id, after))),
    el("label", {}, "Second run", dropdown("Second run", runOptions(), after, (id) => compare(before, id))),
    table("Comparison", ["", "First", "Second"], rows));
  if (!dialog.open) dialog.showModal();
}

/* Frozen cases */
const SCORING = { case: "Scored one by one", group: "Scored as a set", run: "Checked in every run", none: "Not replayed yet" };
function cases() {
  const unique = (key) => ["", ...new Set(data.cases.map((row) => row[key]))].map((value) => [value, value ? value[0].toUpperCase() + value.slice(1) : key === "area" ? "All areas" : "All sets"]);
  const results = el("div");
  const draw = () => {
    const shown = data.cases.filter((row) => (!view.suite || row.suite === view.suite) && (!view.area || row.area === view.area) &&
      `${row.id} ${row.name}`.toLowerCase().includes(view.find.toLowerCase()));
    results.replaceChildren(section(count(shown.length, "case"), null, table("Frozen cases", ["Case", "Area", "Expected result", "Scoring"], shown.map((row) =>
      [el("div", {}, safeLink(row.url, row.name), el("div", { class: "soft" }, `${row.id} · ${row.suite}`)), row.area, row.expected, SCORING[row.scored]]))));
  };
  draw();
  const unused = data.cases.filter((row) => row.scored === "none").length;
  return [
    heading("Fixed examples with known right answers, so every run is judged the same way.", null),
    unused ? el("p", { class: "card" }, `${unused} of the ${data.cases.length} cases are written down but the offline evaluation does not replay them yet.`) : null,
    el("div", { class: "bar filters" },
      dropdown("Area", unique("area"), view.area, (value) => { view.area = value; draw(); }),
      dropdown("Set", unique("suite"), view.suite, (value) => { view.suite = value; draw(); }),
      el("input", { type: "search", placeholder: "Search cases", "aria-label": "Search cases", value: view.find, oninput: (event) => { view.find = event.target.value; draw(); } })),
    results,
  ];
}

/* Regression history */
function download() {
  const url = URL.createObjectURL(new Blob([JSON.stringify(data.lessons, null, 2)], { type: "application/json" }));
  el("a", { href: url, download: "digest-regression-history.json" }).click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
function history() {
  const areas = ["", ...new Set(data.lessons.map((row) => row.area))];
  const shown = data.lessons.filter((row) => !view.lessons || row.area === view.lessons);
  return [
    heading("What went wrong, the rule that now prevents it, and the test that checks it.", el("button", { type: "button", onclick: download }, "Download evidence")),
    el("div", { class: "bar filters" },
      dropdown("Area", areas.map((area) => [area, area ? area[0].toUpperCase() + area.slice(1) : "All areas"]), view.lessons, (value) => { view.lessons = value; render(); }),
      el("span", { class: "soft" }, count(shown.length, "failure") + ", newest first")),
    ...shown.map((row) => el("article", { class: "card lesson" },
      el("div", { class: "bar" }, el("span", { class: "soft small" }, `${row.area[0].toUpperCase() + row.area.slice(1)} · PR #${row.pr}`),
        badge(row.corrected ? ["Fixed", "good"] : ["Fix not recorded", "wait"])),
      el("h2", {}, row.observation),
      el("p", {}, el("b", {}, "Rule: "), row.invariant),
      el("p", { class: "soft small" }, "Test: ", el("code", {}, row.test)),
      el("div", { class: "links" }, link(github(`pull/${row.pr}`), "Pull request"),
        row.failed ? link(github(`commit/${row.failed}`), "Failing version") : null,
        row.corrected ? link(github(`commit/${row.corrected}`), "Fixed version") : null))),
  ];
}

function page() {
  const name = location.hash.slice(1);
  return name in TITLES ? name : "review";
}
function render() {
  if (!data) return;
  document.querySelectorAll("nav a").forEach((item) => {
    if (item.hash === "#" + page()) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  });
  const focused = document.activeElement?.getAttribute("aria-label") || document.activeElement?.textContent;
  main.replaceChildren(...{ review, cases, history }[page()]().filter(Boolean));
  if (document.activeElement === document.body && focused) {
    [...main.querySelectorAll("button, select")].find((node) => (node.getAttribute("aria-label") || node.textContent) === focused)?.focus();
  }
}

window.addEventListener("hashchange", () => { render(); scrollTo(0, 0); });
fetch("/api/data")
  .then((response) => (response.ok ? response.json() : Promise.reject(new Error(response.status))))
  .then((payload) => {
    data = payload;
    view.run = data.runs.at(-1)?.id;
    document.getElementById("footer").append("Filled automatically from the ", link(`https://github.com/${data.repo}`, "public repository"), ", refreshed about once an hour. Dates are in Chicago time.");
    render();
  })
  .catch(() => main.replaceChildren(el("p", { class: "card" }, "The results could not be loaded. Reload the page to try again.")));
