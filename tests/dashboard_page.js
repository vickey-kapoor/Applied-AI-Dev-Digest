// Runs dashboard/app.js against a small stand-in for the browser's document.
// Reads {data, steps} on stdin, performs the steps as a visitor would, and
// prints the visible text of the page and of the dialog after each one.
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");

class Text {
  constructor(value) { this.value = String(value); }
  get textContent() { return this.value; }
}
class Element {
  constructor(tag) {
    Object.assign(this, { tag, attributes: {}, children: [], listeners: {}, style: {}, open: false, hidden: false, clientWidth: 640, offsetWidth: 100 });
  }
  append(...nodes) { this.children.push(...nodes.map((node) => (typeof node === "object" ? node : new Text(node)))); }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name] ?? null; }
  removeAttribute(name) { delete this.attributes[name]; }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  get textContent() { return this.children.map((child) => child.textContent).join(" "); }
  set textContent(value) { this.children = [new Text(value)]; }
  get hash() { return this.attributes.href; }
  all() { return this.children.flatMap((child) => (child instanceof Element ? [child, ...child.all()] : [])); }
  querySelectorAll(selector) { return this.all().filter((node) => selector.split(", ").includes(node.tag)); }
  showModal() { this.open = true; }
  close() { this.open = false; }
  focus() {}
}

const { data, steps } = JSON.parse(fs.readFileSync(0, "utf8"));
const ids = { main: new Element("main"), compare: new Element("dialog"), footer: new Element("footer") };
const links = ["#review", "#cases", "#history"].map((href) => {
  const link = new Element("a");
  link.setAttribute("href", href);
  return link;
});
const body = new Element("body");
const events = {};
const location = { hash: "" };
const document = {
  body,
  activeElement: body,
  createElement: (tag) => new Element(tag),
  createElementNS: (_, tag) => new Element(tag),
  getElementById: (id) => ids[id],
  querySelectorAll: () => links,
};
const fetch = async () => ({ ok: data !== null, status: data ? 200 : 502, json: async () => data });
const window = { addEventListener: (name, listener) => { events[name] = listener; } };
vm.runInNewContext(fs.readFileSync(path.join(__dirname, "..", "dashboard", "app.js"), "utf8"),
  { document, window, location, fetch, scrollTo() {}, Blob, URL, setTimeout });

function control(label) {
  const root = ids.compare.open ? ids.compare : ids.main;
  const found = root.all().find((node) => ["button", "select", "input"].includes(node.tag) &&
    (node.getAttribute("aria-label") || node.textContent) === label);
  if (!found) throw new Error(`no control named ${label}`);
  return found;
}
function perform([action, target, value]) {
  if (action === "open") {
    location.hash = target;
    events.hashchange();
  } else if (action === "click") {
    control(target).listeners.click();
  } else {
    const node = control(target);
    const allowed = node.tag !== "select" || node.all().some((option) => option.getAttribute("value") === value);
    if (!allowed) throw new Error(`${target} does not offer ${value}`);
    node.listeners[node.tag === "select" ? "change" : "input"]({ target: { value } });
  }
}
setTimeout(() => {
  const look = () => ({ page: ids.main.textContent, dialog: ids.compare.open ? ids.compare.textContent : null,
    section: links.find((link) => link.getAttribute("aria-current"))?.hash ?? null });
  const views = [look()];
  for (const step of steps) {
    perform(step);
    views.push(look());
  }
  console.log(JSON.stringify(views));
}, 0);
