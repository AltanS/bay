/* Draws Mermaid diagrams with the site's own colors. Loaded only on pages that have one. */
import mermaid from 'https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs';

const wraps = Array.from(document.querySelectorAll('.mermaid-wrap'));
const nodes = wraps.map((w) => w.querySelector('pre.mermaid')).filter(Boolean);
for (const el of nodes) el.dataset.src = el.textContent;

/* Mermaid needs plain colors, so read what the browser made of each variable. */
function color(name) {
  const probe = document.createElement('i');
  probe.style.color = 'var(--' + name + ')';
  document.body.appendChild(probe);
  const value = getComputedStyle(probe).color;
  probe.remove();
  return value;
}

/* Boxes look like the hardware in the site's own graphics: dark cases joined by cables. */
function theme() {
  const ink = color('ink');
  const label = '#f2f3f5', box = '#2a2c31', edge = '#5b5f69';
  const cable = color('muted'), panel = color('panel'), group = color('bg'), rim = color('line-2');
  return {
    theme: 'base',
    themeVariables: {
      fontFamily: getComputedStyle(document.body).fontFamily,
      fontSize: '16px',
      background: panel,
      primaryColor: box, primaryTextColor: label, primaryBorderColor: edge,
      secondaryColor: box, tertiaryColor: group,
      lineColor: cable, textColor: ink, titleColor: ink,
      clusterBkg: group, clusterBorder: rim, edgeLabelBackground: panel,
      actorBkg: box, actorBorder: edge, actorTextColor: label, actorLineColor: cable,
      signalColor: cable, signalTextColor: ink, loopTextColor: ink, labelTextColor: label,
      labelBoxBkgColor: box, labelBoxBorderColor: edge,
      noteBkgColor: color('mark'), noteBorderColor: rim, noteTextColor: ink,
      activationBkgColor: color('hot'), activationBorderColor: color('hot'),
    },
    themeCSS: '.node rect, rect.actor { rx: 5px; ry: 5px; } .cluster rect { rx: 7px; ry: 7px; }'
      + ` .edgeLabel, .edgeLabel p, .edgeLabel span { color: ${ink} !important; }`
      + ' .flowchart-link { stroke-width: 3px !important; } .messageLine0, .messageLine1 { stroke-width: 2.5px !important; }',
    flowchart: { useMaxWidth: false },
    sequence: { useMaxWidth: false },
  };
}

/* Shrink a wide diagram to fit, but never so far that the text is unreadable. */
function fit(wrap) {
  const svg = wrap.querySelector('svg');
  if (!svg) return;
  /* Read the attribute: viewBox.baseVal can still be 0 right after Mermaid adds the SVG. */
  const natural = Number((svg.getAttribute('viewBox') || '').split(/[\s,]+/)[2]);
  if (!natural) return;
  const room = wrap.querySelector('.mermaid-scroll').clientWidth - 36;
  svg.style.maxWidth = 'none';
  svg.style.height = 'auto';
  svg.style.width = Math.round(Math.min(natural, Math.max(room, natural * 0.78))) + 'px';
}

/* Mermaid can set the size of a diagram after run() returns, so fit it whenever that changes. */
for (const wrap of wraps) {
  new MutationObserver(() => fit(wrap)).observe(wrap, {
    childList: true, subtree: true, attributes: true, attributeFilter: ['viewBox'],
  });
}

let busy = false;
let again = false;
async function render() {
  if (busy) { again = true; return; }
  busy = true;
  try {
    do {
      again = false;
      mermaid.initialize({ startOnLoad: false, securityLevel: 'strict', ...theme() });
      for (const el of nodes) {
        el.removeAttribute('data-processed');
        el.textContent = el.dataset.src;
      }
      await mermaid.run({ nodes });
      for (const w of wraps) { w.dataset.mermaidState = 'ready'; fit(w); }
    } while (again);
  } finally {
    busy = false;
  }
}

document.fonts.ready.then(render);
window.addEventListener('bay-theme-change', render);
window.addEventListener('resize', () => wraps.forEach(fit));
matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => {
  if (!document.documentElement.getAttribute('data-theme')) render();
});
