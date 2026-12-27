// The 「Gideon 模型」 panel. It only draws the page model from core.build_page and sends back each control's {op,data} as is;
// never put model names / criteria here. Dropdown values always come from a re-read page, never show a new value before it takes effect. UI text is Chinese by design.
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const REFRESH_MS = 60000;

const STYLE = `
:host{display:block;background:var(--primary-background-color);min-height:100vh;color:var(--primary-text-color)}
*{box-sizing:border-box;min-width:0;overflow-wrap:anywhere}
header{display:flex;align-items:center;gap:8px;padding:8px 12px;background:var(--app-header-background-color);
  color:var(--app-header-text-color,#fff);position:sticky;top:0;z-index:2}
header h1{font-size:20px;font-weight:400;margin:0;flex:1}
main{max-width:1200px;margin:0 auto;padding:12px}
h2{font-size:16px;margin:20px 4px 8px}
.grid{display:grid;gap:12px;grid-template-columns:repeat(auto-fill,minmax(min(330px,100%),1fr));align-items:start}
.card{background:var(--card-background-color);border-radius:12px;padding:12px;
  box-shadow:var(--ha-card-box-shadow,0 1px 3px rgba(0,0,0,.2))}
.card h3{margin:0 0 4px;font-size:16px}
.muted{color:var(--secondary-text-color);font-size:13px}
.tag{font-size:12px;border-radius:8px;padding:1px 8px;background:var(--divider-color);margin-left:6px}
.tag.changed{background:var(--warning-color,#ffa600);color:#000}
.row{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin:4px 0}
.order .row span{flex:1}
.engine{border-top:1px solid var(--divider-color);padding-top:8px;margin-top:8px}
.picks{display:grid;grid-template-columns:minmax(0,3fr) minmax(0,1.3fr);gap:6px;margin-top:4px}
select,button{font:inherit;color:var(--primary-text-color);background:var(--card-background-color);
  border:1px solid var(--divider-color);border-radius:8px;padding:6px 8px;min-height:36px;max-width:100%}
select{width:100%}
.row select{width:auto}
button{cursor:pointer}
button:disabled,select:disabled{opacity:.45;cursor:default}
.banner{border-radius:8px;padding:10px 12px;margin-bottom:10px;border:1px solid var(--divider-color);
  background:var(--card-background-color)}
.banner.bad{border-color:var(--error-color,#db4437);color:var(--error-color,#db4437)}
.banner.good{border-color:var(--success-color,#43a047)}
.warn{color:var(--error-color,#db4437);font-size:13px}
details{margin-bottom:8px}
summary{cursor:pointer;padding:4px 0}
.feature{border-top:1px solid var(--divider-color);padding:6px 0;cursor:pointer}
`;

class GideonModelsPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._page = null;
    this._note = null;
    this._busy = false;
    this._open = new Set();
    this._actions = [];
    this.shadowRoot.addEventListener("click", (e) => this._click(e));
    this.shadowRoot.addEventListener("change", (e) => this._change(e));
    this.shadowRoot.addEventListener("toggle", (e) => {
      const id = e.target.dataset && e.target.dataset.group;
      if (id !== undefined) this._open[e.target.open ? "add" : "delete"](id);
    }, true);
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    if (menu) menu.hass = hass;
    if (first) this._load();
  }

  set narrow(v) {
    this._narrow = v;
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    if (menu) menu.narrow = v;
  }

  connectedCallback() {
    this._timer = setInterval(() => {
      const picking = this.shadowRoot.activeElement && this.shadowRoot.activeElement.tagName === "SELECT";
      if (this._hass && !this._busy && !picking && !document.hidden) this._load();
    }, REFRESH_MS);
    if (this._hass) this._load();
  }

  disconnectedCallback() {
    clearInterval(this._timer);
  }

  async _load() {
    const mine = (this._seq = (this._seq || 0) + 1);
    let page;
    try {
      page = await this._hass.callWS({ type: "gideon_models/view" });
    } catch (e) {
      // read failed: discard the whole old page, never pass old values off as new
      page = { error: `读不到:${e.message || e.code || "Home Assistant 没回应"}`, levels: [], groups: [],
        catalogs: [], accounts: [], accounts_error: "" };
    }
    if (mine !== this._seq) return;
    this._page = page;
    this._render();
  }

  async _send(action) {
    if (this._busy) return;
    this._busy = true;
    this._note = { kind: "", text: "正在改…" };
    this._render();
    let note;
    try {
      const r = await this._hass.callWS({ type: "gideon_models/change", op: action.op, data: action.data });
      note = { kind: r.ok ? "good" : "bad", text: r.message };
    } catch (e) {
      note = { kind: "bad", text: `结果不明:${e.message || e.code || "Home Assistant 没回应"}。看下面现在的值,别急着再点` };
    }
    await this._load();          // what is shown is always re-read after the change
    this._note = note;
    this._busy = false;
    this._render();
  }

  _click(e) {
    const el = e.composedPath().find((n) => n.dataset && (n.dataset.a !== undefined || n.dataset.jump || n.dataset.reload));
    if (!el || el.tagName === "SELECT" || el.disabled) return;
    if (el.dataset.reload) {
      this._note = null;
      this._load();
    } else if (el.dataset.jump) {
      const card = this.shadowRoot.getElementById(`level-${el.dataset.jump}`);
      if (card) card.scrollIntoView({ behavior: "smooth", block: "start" });
    } else {
      this._send(this._actions[Number(el.dataset.a)]);
    }
  }

  _change(e) {
    const el = e.target;
    if (el.dataset.field !== undefined) {
      const base = this._actions[Number(el.dataset.a)];
      if (el.value) this._send({ op: base.op, data: { ...base.data, [el.dataset.field]: el.value } });
    } else if (el.dataset.add !== undefined && el.value !== "") {
      this._send(this._actions[Number(el.value)]);
    }
  }

  _ref(action) {
    this._actions.push(action);
    return this._actions.length - 1;
  }

  _button(label, action, title) {
    const off = !action || this._busy ? "disabled" : "";
    const ref = action ? `data-a="${this._ref(action)}"` : "";
    return `<button ${ref} ${off} title="${esc(title || label)}">${esc(label)}</button>`;
  }

  _select(control, title) {
    if (!control) return "";
    const opts = control.options.map((o) =>
      `<option value="${esc(o.value)}" ${o.value === control.value ? "selected" : ""}>${esc(o.label)}</option>`).join("");
    return `<select data-field="${esc(control.field)}" data-a="${this._ref(control.action)}" aria-label="${esc(title)}"
      ${this._busy ? "disabled" : ""}>${opts}</select>`;
  }

  _level(lv) {
    const changed = lv.source !== "默认" ? "changed" : "";
    const order = lv.order.map((o, i) => `<div class="row"><span>${i + 1}. ${esc(o.label)}</span>${lv.editable
      ? this._button("↑", o.up, `${o.label} 往前`) + this._button("↓", o.down, `${o.label} 往后`)
        + this._button("✕", o.remove, `去掉 ${o.label}`) : ""}</div>`).join("");
    const add = lv.add.length ? `<select data-add="1" aria-label="加一家" ${this._busy ? "disabled" : ""}>
      <option value="">+ 加一家</option>${lv.add.map((a) =>
        `<option value="${this._ref(a.action)}">${esc(a.label)}</option>`).join("")}</select>` : "";
    const engines = lv.engines.map((e) => `<div class="engine">
      <div class="row"><strong>${esc(e.label)}</strong>${e.shared.length
        ? `<span class="muted">和「${e.shared.map(esc).join("」「")}」共用</span>` : ""}</div>
      ${e.model ? `<div class="picks">${this._select(e.model, `${lv.label} ${e.label} 模型`)}
        ${e.effort ? this._select(e.effort, `${lv.label} ${e.label} 思考档`) : '<span class="muted">档位随模型名</span>'}</div>
        ${e.model.warn ? `<div class="warn">${esc(e.model.warn)}</div>` : ""}
        ${e.reset ? `<div class="row">${this._button("模型恢复默认", e.reset)}</div>` : ""}`
        : `<div class="muted">${esc(e.text)}</div>`}
    </div>`).join("");
    return `<div class="card" id="level-${esc(lv.id)}">
      <h3>${esc(lv.label)}<span class="tag ${changed}">${esc(lv.source)}</span></h3>
      ${lv.note ? `<div class="muted">${esc(lv.note)}</div>` : ""}
      <div class="order">${order}</div>
      <div class="row">${add}${lv.reset_order ? this._button("顺序恢复默认", lv.reset_order) : ""}</div>
      ${engines}
      <div class="engine muted">给这些功能用:${lv.features.map(esc).join("、") || "(没有)"}</div>
    </div>`;
  }

  _group(g) {
    const rows = g.rows.map((r) => `<div class="feature" data-jump="${esc(g.level)}">
      <div>${esc(r.label)}<span class="tag ${r.source !== "默认" ? "changed" : ""}">${esc(r.source)}</span></div>
      <div class="muted">${esc(r.chain)}</div>
      ${r.source === "例外" ? '<div class="muted">顺序写在代码里,面板改不了</div>' : ""}</div>`).join("");
    return `<details class="card" data-group="${esc(g.level)}" ${this._open.has(g.level) ? "open" : ""}>
      <summary>${esc(g.label)}(${g.rows.length} 个功能${g.changed ? `,${g.changed} 个不是默认` : ""})</summary>
      <div class="muted">点一个功能,跳到上面改「${esc(g.label)}」这一档。</div>${rows}</details>`;
  }

  _account(a) {
    const windows = a.windows.map((w) => `<div class="row"><span>${esc(w.label)}:${esc(w.text)}</span>
      <span class="muted">${esc([w.reset, w.read].filter(Boolean).join(" · "))}</span></div>`).join("");
    return `<div class="card"><h3>${esc(a.family)} · ${esc(a.name)}</h3>
      <div class="${a.state_kind === "off" || a.state_kind === "warn" ? "warn" : "muted"}">${esc(a.state)}</div>
      ${windows}${a.lots.map((l) => `<div>${esc(l)}</div>`).join("")}
      ${a.models.length ? `<div class="engine muted">在用:${a.models.map(esc).join(" · ")}</div>` : ""}</div>`;
  }

  _render() {
    const p = this._page;
    this._actions = [];
    const scroller = document.scrollingElement;
    const top = scroller ? scroller.scrollTop : 0;
    let body = '<div class="banner">正在读…</div>';
    if (p) {
      const note = this._note ? `<div class="banner ${this._note.kind}">${esc(this._note.text)}</div>` : "";
      const bad = p.error ? `<div class="banner bad">${esc(p.error)}</div>` : "";
      const tools = `<div class="row">
        <button data-reload="1" ${this._busy ? "disabled" : ""}>重新读</button>
        ${p.refresh ? this._button("刷新模型清单", p.refresh) : ""}
        <span class="muted">读于 ${esc(p.read_at)}</span></div>`;
      const cats = p.catalogs.length ? `<div class="muted">清单更新时间:${p.catalogs.map((c) =>
        `${esc(c.label)} ${esc(c.at)}(${c.count} 个)${c.note ? " · " + esc(c.note) : ""}`).join(";")}</div>` : "";
      const undo = p.undo ? `<div class="row"><span class="muted">${esc(p.undo.text)}</span>
        ${this._button("撤回这一次", p.undo.action)}</div>` : "";
      const levels = p.levels.length ? `<h2>每一档用什么</h2><div class="grid">${p.levels.map((l) => this._level(l)).join("")}</div>` : "";
      const groups = p.groups.length ? `<h2>每个功能现在的顺序</h2>${p.groups.map((g) => this._group(g)).join("")}` : "";
      const accounts = `<h2>号的额度与启停</h2>
        <div class="muted">模型按家族设(上面各档),同一家的号共用;挑哪个号由号池定,启停在号池改。</div>
        ${p.accounts_error ? `<div class="banner bad">额度读不全:${esc(p.accounts_error)}</div>` : ""}
        <div class="grid">${p.accounts.map((a) => this._account(a)).join("")}</div>`;
      body = note + bad + tools + cats + undo + levels + groups + accounts;
    }
    this.shadowRoot.innerHTML = `<style>${STYLE}</style>
      <header><ha-menu-button></ha-menu-button><h1>Gideon 模型</h1></header><main>${body}</main>`;
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    menu.hass = this._hass;
    menu.narrow = this._narrow;
    if (scroller) scroller.scrollTop = top;
  }
}

customElements.define("gideon-models-panel", GideonModelsPanel);
