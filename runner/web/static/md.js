// Markdown for the board's chat: renderMarkdown(text) -> a DocumentFragment built from DOM nodes only
// (textContent, never innerHTML), so a message's text cannot inject markup or script. Links open only
// http(s) URLs. Covered: fenced code (``` or ~~~, with its language and a Copy button), headings, rules,
// quotes, lists (nested by indent), pipe tables, paragraphs (a single newline is kept as a line break);
// inline code, **bold**, *italic*, ~~strike~~, [text](url) and bare URLs.
(function () {
  var FENCE = /^\s*(`{3,}|~{3,})\s*([\w+#.-]*)\s*$/,
      HEAD = /^(#{1,6})\s+(.*?)\s*#*\s*$/,
      RULE = /^\s*([-*_])(\s*\1){2,}\s*$/,
      QUOTE = /^\s*>\s?(.*)$/,
      ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/,
      TSEP = /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$/,
      INLINE = /(`+)([\s\S]*?[^`])\1(?!`)|\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)|(https?:\/\/[^\s<>]*[^\s<>.,;:!?)\]'"])|\*\*([^\s*](?:[\s\S]*?[^\s*])?)\*\*|~~([^\s~](?:[\s\S]*?[^\s~])?)~~|\*([^\s*](?:[^*\n]*?[^\s*])?)\*/g;

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function link(href, text) {
    var a = el('a', null, text);
    a.href = href; a.target = '_blank'; a.rel = 'noopener noreferrer';
    return a;
  }

  function inline(text, parent) {
    var rx = new RegExp(INLINE.source, 'g'), last = 0, m;   // its own lastIndex: bold and italic recurse
    while ((m = rx.exec(text)) !== null) {
      if (m.index > last) parent.appendChild(document.createTextNode(text.slice(last, m.index)));
      if (m[1]) parent.appendChild(el('code', null, m[2].replace(/^ (.*) $/, '$1')));
      else if (m[3]) parent.appendChild(link(m[4], m[3]));
      else if (m[5]) parent.appendChild(link(m[5], m[5]));
      else {
        var tag = m[6] != null ? 'strong' : m[7] != null ? 'del' : 'em', e = el(tag);
        inline(m[6] != null ? m[6] : m[7] != null ? m[7] : m[8], e);
        parent.appendChild(e);
      }
      last = rx.lastIndex;
    }
    if (last < text.length) parent.appendChild(document.createTextNode(text.slice(last)));
  }

  function inlineLines(lines, parent) {      // a single newline inside a paragraph stays a line break
    lines.forEach(function (l, i) { if (i) parent.appendChild(el('br')); inline(l, parent); });
  }

  function cells(line) {
    var s = line.trim().replace(/^\|/, '').replace(/\|$/, '');
    return s.split(/(?<!\\)\|/).map(function (c) { return c.trim().replace(/\\\|/g, '|'); });
  }

  function codeBlock(lang, body) {
    var wrap = el('div', 'md-code'), bar = el('div', 'md-code-bar');
    bar.appendChild(el('span', 'md-lang', lang || 'text'));
    var copy = el('button', 'md-copy', 'Copy');
    copy.type = 'button';
    copy.onclick = function () {
      navigator.clipboard.writeText(body).then(function () {
        copy.textContent = 'Copied'; setTimeout(function () { copy.textContent = 'Copy'; }, 1200);
      }, function () { copy.textContent = 'Copy failed'; });
    };
    bar.appendChild(copy);
    var pre = el('pre'), code = el('code', lang ? 'lang-' + lang : null, body);
    pre.appendChild(code); wrap.appendChild(bar); wrap.appendChild(pre);
    return wrap;
  }

  function list(lines, start) {             // returns [element, next index]
    var base = ITEM.exec(lines[start])[1].length, ordered = /\d/.test(ITEM.exec(lines[start])[2]);
    var root = el(ordered ? 'ol' : 'ul'), li = null, i = start;
    if (ordered) { var n = parseInt(ITEM.exec(lines[start])[2], 10); if (n !== 1) root.start = n; }
    while (i < lines.length) {
      var line = lines[i], m = ITEM.exec(line);
      if (!line.trim()) {                     // a blank line ends the list unless an indented line follows
        if (i + 1 < lines.length && /^\s+\S/.test(lines[i + 1]) && li) { i++; continue; }
        break;
      }
      if (m && m[1].length === base) {
        li = el('li'); inline(m[3], li); root.appendChild(li); i++;
      } else if (m && m[1].length > base && li) {
        var sub = list(lines, i); li.appendChild(sub[0]); i = sub[1];
      } else if (!m && /^\s+\S/.test(line) && li) {
        li.appendChild(el('br')); inline(line.trim(), li); i++;
      } else break;
    }
    return [root, i];
  }

  function blocks(src, out) {
    var lines = src.replace(/\r\n?/g, '\n').split('\n'), i = 0, m;
    while (i < lines.length) {
      var line = lines[i];
      if (!line.trim()) { i++; continue; }
      if ((m = FENCE.exec(line))) {
        var mark = m[1], body = [];
        i++;
        while (i < lines.length && !(lines[i].trim().indexOf(mark[0].repeat(mark.length)) === 0 &&
                                     !lines[i].trim().replace(/^[`~]+/, '').trim())) { body.push(lines[i]); i++; }
        i++;                                   // the closing fence (or the end of an unclosed block)
        out.appendChild(codeBlock(m[2], body.join('\n')));
      } else if ((m = HEAD.exec(line))) {
        var h = el('h' + Math.min(6, m[1].length + 2), 'md-h'); inline(m[2], h); out.appendChild(h); i++;
      } else if (RULE.test(line)) {
        out.appendChild(el('hr')); i++;
      } else if (QUOTE.test(line)) {
        var q = [];
        while (i < lines.length && (m = QUOTE.exec(lines[i]))) { q.push(m[1]); i++; }
        var bq = el('blockquote'); blocks(q.join('\n'), bq); out.appendChild(bq);
      } else if (line.indexOf('|') >= 0 && i + 1 < lines.length && TSEP.test(lines[i + 1])) {
        var wrap = el('div', 'md-table'), t = el('table'), thead = el('thead'), tr = el('tr');
        cells(line).forEach(function (c) { var th = el('th'); inline(c, th); tr.appendChild(th); });
        thead.appendChild(tr); t.appendChild(thead);
        var tb = el('tbody');
        i += 2;
        while (i < lines.length && lines[i].indexOf('|') >= 0 && lines[i].trim()) {
          var r = el('tr');
          cells(lines[i]).forEach(function (c) { var td = el('td'); inline(c, td); r.appendChild(td); });
          tb.appendChild(r); i++;
        }
        t.appendChild(tb); wrap.appendChild(t); out.appendChild(wrap);
      } else if (ITEM.test(line)) {
        var l = list(lines, i); out.appendChild(l[0]); i = l[1];
      } else {
        var para = [];
        while (i < lines.length && lines[i].trim() && !FENCE.test(lines[i]) && !HEAD.test(lines[i]) &&
               !RULE.test(lines[i]) && !QUOTE.test(lines[i]) && !ITEM.test(lines[i]) &&
               !(lines[i].indexOf('|') >= 0 && i + 1 < lines.length && TSEP.test(lines[i + 1]))) { para.push(lines[i]); i++; }
        var p = el('p'); inlineLines(para, p); out.appendChild(p);
      }
    }
    return out;
  }

  window.renderMarkdown = function (text) { return blocks(String(text || ''), document.createDocumentFragment()); };
})();
