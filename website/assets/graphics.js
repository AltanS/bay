// Plays the hardware graphics. The stories come from website/content/flows.toml.
// A part never fades in without a cause: a cable lights up, then the part at its end reacts.
(() => {
  "use strict";
  const calm = matchMedia("(prefers-reduced-motion: reduce)");
  const ease = (t) => (t < 0.5 ? 2 * t * t : 1 - (2 - 2 * t) ** 2 / 2);
  const shown = (el) => el.getClientRects().length > 0;

  // A clock that stops while the graphic is paused, off screen or in a hidden tab.
  class Clock {
    constructor() { this.jobs = new Set(); this.paused = false; this.seen = false; this.last = 0; this.raf = 0; }
    get on() { return !this.paused && this.seen && !document.hidden && this.jobs.size > 0; }
    kick() { if (this.on && !this.raf) { this.last = performance.now(); this.raf = requestAnimationFrame((n) => this.step(n)); } }
    step(now) {
      this.raf = 0;
      const dt = Math.min(now - this.last, 64);
      this.last = now;
      for (const job of [...this.jobs]) {
        job.t = Math.min(job.t + dt, job.ms);
        job.draw(job.ms ? job.t / job.ms : 1);
        if (job.t >= job.ms) { this.jobs.delete(job); job.done(true); }
      }
      if (this.on) this.raf = requestAnimationFrame((n) => this.step(n));
    }
    run(ms, draw = () => {}) { return new Promise((done) => { this.jobs.add({ t: 0, ms, draw, done }); this.kick(); }); }
    clear() { const old = [...this.jobs]; this.jobs.clear(); old.forEach((job) => job.done(false)); }
  }

  class Graphic {
    constructor(root) {
      this.root = root;
      this.flows = JSON.parse(root.querySelector("script[type='application/json']").textContent);
      this.svgs = [...root.querySelectorAll(".g-stage > svg")];
      this.tabs = [...root.querySelectorAll("[data-flow]")];
      this.play = root.querySelector(".g-play");
      this.clock = new Clock();
      this.token = 0;
      this.ended = false;
      this.states = new Map();
      this.words = new Map();
      for (const el of root.querySelectorAll(".g-stage [data-n]")) if (el.dataset.s) this.states.set(el, el.dataset.s);
      for (const el of root.querySelectorAll(".g-stage [data-t]")) this.words.set(el, el.textContent);
      this.tabs.forEach((tab) => tab.addEventListener("click", () => this.open(tab.dataset.flow, 0)));
      for (const flow of this.flows) this.items(flow).forEach((li, i) => li.firstElementChild.addEventListener("click", () => this.open(flow.key, i)));
      this.play.addEventListener("click", () => {
        if (this.ended) return this.open(this.flow.key, 0);
        this.clock.paused = !this.clock.paused;
        this.label();
        this.clock.kick();
      });
      document.addEventListener("visibilitychange", () => this.clock.kick());
      this.cap = document.createElement("div");
      this.cap.className = "g-cap";
      root.querySelector(".g-say").append(this.cap);
      root.classList.add("live");
      this.show(this.flows[0], 0, true);
      if (calm.matches) return;
      this.play.hidden = false;
      this.label();
      new IntersectionObserver(([e]) => {
        this.clock.seen = e.isIntersecting;
        if (e.isIntersecting && !this.token) this.open(this.flows[0].key, 0);
        this.clock.kick();
      }, { threshold: 0.3 }).observe(root.querySelector(".g-stage"));
    }

    items(flow) { return [...this.root.querySelectorAll('[data-steps="' + flow.key + '"] > li')]; }

    label() {
      const mode = this.ended ? "again" : this.clock.paused ? "play" : "pause";
      this.play.dataset.mode = mode;
      this.play.lastElementChild.textContent = { again: "Play again", play: "Play", pause: "Pause" }[mode];
    }

    // Draw the state at the start of step i, as if the steps before it had run.
    show(flow, i, whole = false) {
      this.flow = flow;
      const states = {}, words = {}, used = new Map();
      flow.steps.forEach((s, n) => {
        if (n > i) return;
        const past = n < i || whole;
        s.dark.forEach((w) => used.delete(w));
        Object.assign(states, s.set, past ? s.done : null);
        Object.assign(words, s.text, past ? s.after : null);
        if (past) for (const w of s.wires.flatMap((x) => x.split("+"))) used.set(w.replace(/^-/, ""), s.tone);
      });
      if (flow.cmd !== undefined) words.cmd = flow.cmd;
      for (const [el, base] of this.states) el.dataset.s = states[el.dataset.n] ?? base;
      for (const [el, base] of this.words) el.textContent = words[el.dataset.t] ?? base;
      const lit = flow.steps[i].lit;
      for (const el of this.root.querySelectorAll(".g-stage [data-n]")) el.classList.toggle("lit", lit.includes(el.dataset.n));
      for (const w of this.root.querySelectorAll(".g-stage [data-w]")) {
        const tone = used.get(w.dataset.w);
        w.classList.remove("go", "ok", "bad");
        // A lit cable goes on top of the dark ones that share its path.
        if (tone) { w.classList.add(tone); w.parentNode.append(w); }
        const live = w.querySelector(".w-live");
        live.style.strokeDasharray = tone ? "none" : "0 9999";
        live.style.strokeDashoffset = 0;
      }
      this.root.querySelectorAll(".spark").forEach((x) => x.remove());
      this.tabs.forEach((t) => t.setAttribute("aria-pressed", t.dataset.flow === flow.key));
      this.root.querySelectorAll("[data-steps]").forEach((ol) => { ol.hidden = ol.dataset.steps !== flow.key; });
      if (this.cap.dataset.flow !== flow.key) {
        this.cap.dataset.flow = flow.key;
        this.cap.innerHTML = flow.steps.map((s) => "<p>" + s.say + "</p>").join("");
      }
      [...this.cap.children].forEach((p, n) => p.classList.toggle("now", n === i));
      this.items(flow).forEach((li, n) => {
        li.classList.toggle("now", n === i);
        li.classList.toggle("past", n < i);
        li.firstElementChild.setAttribute("aria-current", n === i ? "step" : "false");
        li.style.setProperty("--p", n < i ? 1 : 0);
      });
    }

    end(step) {
      for (const [el] of this.states) if (step.done[el.dataset.n]) el.dataset.s = step.done[el.dataset.n];
      for (const [el] of this.words) if (step.after[el.dataset.t] !== undefined) el.textContent = step.after[el.dataset.t];
    }

    async light(names, tone) {
      const jobs = [];
      for (const raw of names.split("+")) {
        const back = raw.startsWith("-");
        for (const w of this.root.querySelectorAll('.g-stage [data-w="' + raw.replace(/^-/, "") + '"]')) {
          const path = w.querySelector(".w-live"), len = path.getTotalLength();
          w.classList.remove("go", "ok", "bad");
          w.classList.add(tone);
          w.parentNode.append(w);
          if (!shown(w.ownerSVGElement)) { path.style.strokeDasharray = "none"; continue; }
          const spark = document.createElementNS("http://www.w3.org/2000/svg", "circle");
          spark.setAttribute("class", "spark " + tone);
          spark.setAttribute("r", 6);
          w.append(spark);
          jobs.push(this.clock.run(Math.min(1100, Math.max(420, len * 2.4)), (t) => {
            const at = ease(t) * len;
            path.style.strokeDasharray = at + " " + (len + 20);
            path.style.strokeDashoffset = back ? at - len : 0;
            const p = path.getPointAtLength(back ? len - at : at);
            spark.setAttribute("cx", p.x);
            spark.setAttribute("cy", p.y);
          }).then((ok) => { spark.remove(); return ok; }));
        }
      }
      return (await Promise.all(jobs)).every(Boolean);
    }

    async open(key, i) {
      const flow = this.flows.find((f) => f.key === key);
      const turn = ++this.token;
      this.clock.clear();
      this.clock.paused = false;
      this.ended = false;
      this.label();
      if (calm.matches) return this.show(flow, i, true);
      if (i === 0 && flow.cmd) {
        this.show(flow, 0);
        const words = [...this.words.keys()].filter((el) => el.dataset.t === "cmd");
        const ok = await this.clock.run(flow.cmd.length * 60, (t) => words.forEach((el) => { el.textContent = flow.cmd.slice(0, Math.round(t * flow.cmd.length)); }));
        if (!ok) return;
      }
      for (; i < flow.steps.length; i++) {
        const step = flow.steps[i], li = this.items(flow)[i];
        this.show(flow, i);
        const read = this.clock.run(1500 + step.say.replace(/<[^>]+>/g, "").length * 38, (t) => li.style.setProperty("--p", t));
        if (!(await this.clock.run(260))) return;
        for (const w of step.wires) if (!(await this.light(w, step.tone))) return;
        if (Object.keys(step.set).length && !(await this.clock.run(1250))) return;
        if (turn !== this.token) return;
        this.end(step);
        if (!(await read)) return;
      }
      this.ended = true;
      this.label();
    }
  }
  document.querySelectorAll(".g[data-g]").forEach((el) => new Graphic(el));

  // The rack on the front page: put an app in the free bay, or take it out.
  const rack = document.querySelector("[data-rack]");
  if (rack) {
    const lcd = rack.querySelector("[data-lcd]"), names = ["docs", "forum", "mail", "status"];
    const pause = (ms) => new Promise((done) => setTimeout(done, calm.matches ? 0 : ms));
    let turn = 0, next = 0;
    const say = async (mine, prompt, text, tone) => {
      lcd.dataset.tone = tone;
      if (calm.matches || !prompt) { if (mine === turn) lcd.textContent = prompt + text; return; }
      for (let n = 0; n <= text.length && mine === turn; n++) { lcd.textContent = prompt + text.slice(0, n); await pause(55); }
    };
    const boot = async (mine, cad, name) => {
      await say(mine, "$ ", "bay up", "go");
      await pause(250);
      if (mine !== turn) return;
      cad.dataset.s = "in wait";
      say(mine, "", name + ": starting", "wait");
      await pause(1500);
      if (mine !== turn) return;
      cad.dataset.s = "in on";
      say(mine, "", name + ": healthy", "ok");
      await pause(1100);
      if (mine === turn) say(mine, "", name + ".example.com is online", "ok");
    };
    const slot = rack.querySelector(".slot.free");
    const spare = () => {
      slot.innerHTML = '<button type="button" class="bay-btn"><span>free bay</span><b>Put an app in</b></button>';
      slot.firstElementChild.addEventListener("click", () => {
        const name = names[next++ % names.length], mine = ++turn;
        first.dataset.s = "in on";
        slot.innerHTML = '<div class="cad" data-s="out off"><b>' + name + "</b><span>" + name + '.example.com</span><i class="led"></i><button type="button" class="latch" aria-label="Take ' + name + ' out"></button></div>';
        const cad = slot.firstElementChild;
        cad.querySelector(".latch").addEventListener("click", async () => {
          const again = ++turn;
          cad.dataset.s = "out off";
          say(again, "", name + ": removed", "off");
          await pause(420);
          if (again === turn) { spare(); slot.firstElementChild.focus({ preventScroll: true }); }
        });
        cad.getBoundingClientRect();
        cad.querySelector(".latch").focus({ preventScroll: true });
        boot(mine, cad, name);
      });
    };
    const first = rack.querySelector("[data-first]");
    spare();
    const mine = ++turn;
    pause(700).then(() => boot(mine, first, "api"));
  }

  // Icons in a grid click into place when they come into view.
  if (!calm.matches && "IntersectionObserver" in window) {
    const io = new IntersectionObserver((all) => all.forEach((e) => { if (e.isIntersecting) { e.target.classList.add("seated"); io.unobserve(e.target); } }), { threshold: 0.25 });
    document.querySelectorAll(".icons").forEach((el) => { el.classList.add("armed"); io.observe(el); });
  }
})();
