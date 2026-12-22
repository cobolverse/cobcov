import { $, $$, esc, cobol, json } from "./kit.js";

const site = await json("data/site.json");
$("[data-commit]").textContent = site.commit.slice(0, 7);
$("[data-commit]").href = `https://github.com/cobolverse/cobcov/commit/${site.commit}`;

$("#tests").innerHTML = site.tests.map((t, i) => `<label><input type="checkbox" value="${i}" ${t.example ? "checked" : ""}><span>${esc(t.name)}</span></label>`).join("");
$("#src").innerHTML = cobol(site.source);
const rows = $$("#src .ln");

const percent = (id, hit, of) => {
  const p = `${Math.floor((100 * hit) / of)}%`;
  $(id).textContent = p;
  $(id).nextElementSibling.style.setProperty("--p", p);
};

function update() {
  const chosen = $$("#tests input:checked").map((i) => site.tests[i.value]);
  // what cobcov does with its data files: add them up
  const lines = Object.keys(site.tests[0].lines), hits = {}, gaps = {};
  let ran = 0, ways = 0, taken = 0;
  for (const l of lines) {
    hits[l] = chosen.reduce((sum, t) => sum + Math.max(...t.lines[l]), 0);
    if (hits[l]) ran++;
  }
  for (const [l, points] of Object.entries(site.tests[0].branches)) points.forEach((point, p) => point.labels.forEach((label, w) => {
    ways++;
    if (chosen.some((t) => t.branches[l][p].hits[w])) taken++;
    else (gaps[l] ??= []).push(label);
  }));
  rows.forEach((row, i) => {
    const l = i + 1, counted = l in hits;
    row.classList.remove("ran", "missed", "part");
    delete row.dataset.hits;
    if (!counted) return;
    row.classList.add(!hits[l] ? "missed" : gaps[l] ? "part" : "ran");
    if (hits[l]) row.dataset.hits = `${hits[l]}×` + (gaps[l] ? `  never: ${gaps[l].join(", ")}` : "");
  });
  percent("#lines", ran, lines.length);
  percent("#branches", taken, ways);
  const next = site.tests.find((t) => !chosen.includes(t) && Object.entries(t.lines).some(([l, h]) => Math.max(...h) && !hits[l]));
  $("#next").textContent = ran === lines.length && taken === ways ? "Every line and every branch has run."
    : next ? `Some lines are still red. Try “${next.name}”.` : "The lines are done, but a branch is still open.";
}
$("#tests").addEventListener("change", update);
update();

const names = Object.keys(site.reports);
$("#formats").innerHTML = names.map((n) => `<button class="btn s" role="tab" type="button">${n}</button>`).join("");
const open = (n) => {
  $$("#formats button").forEach((b) => b.setAttribute("aria-selected", b.textContent === n));
  $("#report").textContent = site.reports[n];
};
$("#formats").addEventListener("click", (e) => e.target.matches("button") && open(e.target.textContent));
open(names[0]);
