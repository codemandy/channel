#!/usr/bin/env python3
"""Serve the Channel archive: on the Mac inside the app, online as channel.innercity-life.com (api/index.py)."""

from __future__ import annotations

import html
import json
import hashlib
import mimetypes
import os
import re
import sqlite3
import subprocess
import threading
import time
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

import museums
from museums import fold

ROOT = Path(__file__).parent
DATABASE = Path(os.getenv("ARENA_DATABASE", ROOT / "archive.db"))
ASSETS = Path(os.getenv("ARENA_ASSETS", ROOT / "assets"))
# A regenerable cache; the Mac app keeps it outside iCloud so it never syncs.
THUMBS = Path(os.getenv("ARENA_THUMBS", ASSETS.parent / "thumbs"))
THUMB_EDGE = 800
THUMB_MIN_BYTES = 250_000
READ_ONLY = os.getenv("ARENA_READONLY") == "1"
# The online copy (api/index.py): read-only, favorites only, part of innercity-life.com.
ONLINE = os.getenv("CHANNEL_ONLINE") == "1"
HUB_URL = "https://www.innercity-life.com"
# How a channel lays out its blocks; the first is the default.
BLOCK_VIEWS = ("large", "small", "stack", "abc")
SEARCH_PAGE = 60
# MoMA's list is an 80 MB download, so only the Mac keeps it. Next to the thumbnails: a cache too.
MUSEUMS = museums.Museums(None if ONLINE else museums.Collection(THUMBS.parent / "moma.db"))


def esc(value: object) -> str:
    return html.escape(str(value or ""))


def title_markup(value: object) -> str:
    return esc(value).replace("_", "_<wbr>")


def search_archive(connection: sqlite3.Connection, query: str) -> tuple[list[sqlite3.Row], list[sqlite3.Row], dict[int, list[tuple[int, str]]]]:
    """(channels, blocks, block id → its channels) where every word of the query appears.

    A block is searched in its name, text, description, note, link and the names of
    the channels it is in; author_name is the Are.na account, not the artist, so it is
    left out. Name matches come first. Matching happens here rather than in SQL,
    which can't ignore accents, so % and _ are ordinary characters.
    """
    words = fold(query).split()
    if not words:
        return [], [], {}
    memberships: dict[int, list[tuple[int, str]]] = {}
    for row in connection.execute("SELECT cb.block_id, c.id, c.title, c.slug FROM channel_blocks cb JOIN channels c ON c.id = cb.channel_id ORDER BY lower(c.title)"):
        memberships.setdefault(row["block_id"], []).append((row["id"], row["title"] or row["slug"] or "Untitled channel"))

    channels = []
    for row in connection.execute("SELECT c.*, COUNT(cb.block_id) AS block_count FROM channels c LEFT JOIN channel_blocks cb ON cb.channel_id = c.id GROUP BY c.id ORDER BY lower(c.title)"):
        title = fold(row["title"] or row["slug"])
        text = f"{title}\n{fold(row['description'])}"
        if all(word in text for word in words):
            channels.append((sum(word not in title for word in words), row))

    blocks = []
    # Nested-channel blocks are left out: the channel itself is listed above.
    for row in connection.execute("SELECT b.*, a.path AS asset_path, a.content_type AS asset_content_type FROM blocks b LEFT JOIN assets a ON a.block_id = b.id WHERE b.type != 'channel' ORDER BY COALESCE(b.updated_at, '') DESC, b.id"):
        title = fold(row["title"])
        names = fold("\n".join(name for _, name in memberships.get(row["id"], [])))
        note = row["note"] if "note" in row.keys() else ""
        link = row["source_url"] or ""
        text = "\n".join((title, names, fold(row["content"]), fold(row["description"]), fold(note), fold(f"{link}\n{unquote(link)}")))
        if all(word in text for word in words):
            blocks.append(((sum(word not in title for word in words), sum(word not in names for word in words)), row))

    # Stable sorts: the SQL order (by name, newest first) stays within each rank.
    channels.sort(key=lambda item: item[0])
    blocks.sort(key=lambda item: item[0])
    return [row for _, row in channels], [row for _, row in blocks], memberships


# Select blocks in a channel, or channels on the main page, and act on them together.
# Click SELECT (or ⌘-click / shift-click an item) to start. A plain string, so no doubled braces.
SELECTION_SCRIPT = r"""<script>
(() => {
  const bar = document.getElementById('selection-bar');
  const grid = document.querySelector('[data-select-kind]');
  if (!bar || !grid) return;
  const kind = grid.dataset.selectKind;
  const channelId = kind === 'blocks' ? grid.dataset.dropChannel : '';
  const toggle = document.querySelector('[data-select-toggle]');
  const count = document.getElementById('selection-count');
  const selectAllButton = bar.querySelector('[data-batch="all"]');
  const dialog = document.getElementById('batch-dialog');
  const form = document.getElementById('batch-form');
  const selected = new Set();
  let selecting = false;
  let anchor = null;
  let run = null;
  const allItems = () => [...grid.querySelectorAll('[data-select-id]')];
  const visibleItems = () => allItems().filter((item) => item.offsetParent !== null);
  const selectedIds = () => allItems().map((item) => item.dataset.selectId).filter((id) => selected.has(id));
  const noun = (n) => `${n} ${kind === 'blocks' ? (n === 1 ? 'block' : 'blocks') : (n === 1 ? 'channel' : 'channels')}`;
  const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const nameOf = (id) => grid.querySelector(`[data-select-id="${CSS.escape(id)}"] :is(h2, h3)`)?.textContent.trim() || '';
  const render = () => {
    allItems().forEach((item) => item.classList.toggle('is-selected', selected.has(item.dataset.selectId)));
    count.textContent = `${selected.size} SELECTED`;
    bar.querySelectorAll('[data-needs]').forEach((button) => { button.disabled = selected.size < Number(button.dataset.needs); });
    const visible = visibleItems();
    selectAllButton.textContent = visible.length && visible.every((item) => selected.has(item.dataset.selectId)) ? 'SELECT NONE' : 'SELECT ALL';
    bar.hidden = !selecting;
    document.body.classList.toggle('selecting', selecting);
    if (toggle) {
      toggle.setAttribute('aria-pressed', String(selecting));
      toggle.textContent = kind === 'channels' ? (selecting ? 'Done' : 'Select') : (selecting ? 'DONE SELECTING' : 'SELECT BLOCKS');
    }
  };
  const setSelecting = (on) => {
    selecting = on;
    if (!on) { selected.clear(); anchor = null; }
    render();
  };
  const selectAll = () => {
    const visible = visibleItems();
    const all = visible.every((item) => selected.has(item.dataset.selectId));
    visible.forEach((item) => all ? selected.delete(item.dataset.selectId) : selected.add(item.dataset.selectId));
    render();
  };
  if (toggle) toggle.addEventListener('click', () => setSelecting(!selecting));
  // Captured before the page's own click handling, so a selecting click never opens a block or channel.
  document.addEventListener('click', (event) => {
    const item = event.target.closest('[data-select-id]');
    if (!item || !grid.contains(item) || !modal.hidden) return;
    if (!selecting && !event.metaKey && !event.shiftKey) return;
    event.preventDefault();
    event.stopPropagation();
    const id = item.dataset.selectId;
    const visible = visibleItems();
    const from = visible.findIndex((other) => other.dataset.selectId === anchor);
    if (event.shiftKey && from >= 0) {
      const to = visible.indexOf(item);
      visible.slice(Math.min(from, to), Math.max(from, to) + 1).forEach((other) => selected.add(other.dataset.selectId));
    } else if (selected.has(id)) {
      selected.delete(id);
    } else {
      selected.add(id);
    }
    anchor = id;
    selecting = true;
    render();
  }, true);
  document.addEventListener('keydown', (event) => {
    if (!modal.hidden || dialog.open || event.target.closest('input, textarea, select, [contenteditable]')) return;
    if (selecting && (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'a') { event.preventDefault(); selectAll(); }
    else if (selecting && event.key === 'Escape') setSelecting(false);
    else if (selected.size && (event.key === 'Backspace' || event.key === 'Delete')) { event.preventDefault(); openAction('delete'); }
  });
  bar.addEventListener('click', (event) => {
    const button = event.target.closest('[data-batch]');
    if (!button || button.disabled) return;
    if (button.dataset.batch === 'done') setSelecting(false);
    else if (button.dataset.batch === 'all') selectAll();
    else openAction(button.dataset.batch);
  });

  const post = async (path, fields) => {
    const body = new URLSearchParams(fields);
    for (const id of selectedIds()) body.append(kind === 'blocks' ? 'block_ids' : 'channel_ids', id);
    if (channelId) body.append('channel_id', channelId);
    const response = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, body });
    if (!response.ok) {
      const page = new DOMParser().parseFromString(await response.text(), 'text/html');
      throw new Error(page.querySelector('.notice p')?.textContent || 'The archive could not be updated.');
    }
    return response.json();
  };
  // Mirrors batch_titles() in server.py so the preview matches what gets saved.
  const batchTitles = (title, n, numbered) => {
    if (!numbered || (n === 1 && !title.includes('#'))) return Array(n).fill(title);
    const width = String(n).length;
    return Array.from({ length: n }, (_, index) => {
      const number = String(index + 1).padStart(width, '0');
      return title.includes('#') ? title.replaceAll('#', number) : `${title} ${number}`;
    });
  };
  const footer = (label, danger = false) => `<p class='batch-error' hidden></p><div class='batch-actions'><button type='button' data-cancel>CANCEL</button><button type='submit' class='${danger ? 'danger' : ''}'>${esc(label)}</button></div>`;
  const field = (name) => form.elements.namedItem(name);
  const checked = (name) => (field(name)?.checked ? '1' : '0');

  const openAction = async (action) => {
    const ids = selectedIds();
    const n = ids.length;
    if (!n) return;
    const things = noun(n).toUpperCase();
    if (action === 'rename') {
      form.innerHTML = `<p class='eyebrow'>RENAME ${things}</p>
        <label class='batch-field'><span>New name</span><input name='title' required autocomplete='off' value='${esc(nameOf(ids[0]))}'></label>
        ${n > 1 ? `<label class='batch-check'><input type='checkbox' name='numbered' checked> Number them in order. Put <b>#</b> in the name to place the number.</label>` : ''}
        <p class='batch-hint' data-preview></p>${footer(`RENAME ${things}`)}`;
      const preview = () => {
        const names = batchTitles(field('title').value.trim(), n, field('numbered')?.checked);
        form.querySelector('[data-preview]').textContent = n > 1 && names[0] ? `→ ${names.length > 3 ? `${names[0]}, ${names[1]} … ${names.at(-1)}` : names.join(', ')}` : '';
      };
      form.oninput = preview;
      preview();
      run = () => post(kind === 'blocks' ? '/rename-blocks' : '/rename-channels', { title: field('title').value.trim(), numbered: checked('numbered') });
    } else if (action === 'merge') {
      form.innerHTML = `<p class='eyebrow'>MERGE ${things}</p>
        <p class='batch-hint'>Their blocks go into one new channel, in order. Where one of them sits inside another channel, the new channel takes its place.</p>
        <label class='batch-field'><span>New channel name</span><input name='title' required autocomplete='off' placeholder='Name the merged channel'></label>
        <label class='batch-check'><input type='checkbox' name='keep'> Keep the original channels</label>${footer('MERGE')}`;
      run = () => post('/merge-channels', { title: field('title').value.trim(), keep: checked('keep') });
    } else if (action === 'delete') {
      const detail = kind === 'blocks'
        ? 'They are taken out of this channel. A block that is also in another channel stays there; the rest are deleted with their files.'
        : 'Their blocks are deleted with their files, unless a block is also in another channel.';
      form.innerHTML = `<p class='eyebrow'>DELETE ${things}</p><p class='batch-question'>Delete ${esc(noun(n))}?</p><p class='batch-hint'>${detail} This can’t be undone.</p>${footer(`DELETE ${things}`, true)}`;
      run = () => post(kind === 'blocks' ? '/delete-blocks' : '/delete-channels', {});
    } else if (action === 'move') {
      await openMove(ids, things);
    }
    form.querySelector('.batch-error').hidden = true;
    if (!dialog.open) dialog.showModal();
    // Deleting can't be undone, so Return alone never confirms it.
    (form.querySelector('input:not([type=checkbox])') || form.querySelector(action === 'delete' ? '[data-cancel]' : '[type=submit]')).focus();
    form.querySelector('input[name=title]')?.select();
  };

  // Pick an existing channel from the list, or type a name to make a new one.
  const openMove = async (ids, things) => {
    const nestNote = kind === 'blocks'
      ? `<label class='batch-check' data-new-only hidden><input type='checkbox' name='nest' checked> Put the new channel inside this one</label><label class='batch-check'><input type='checkbox' name='keep'> Keep them in this channel too</label>`
      : `<p class='batch-hint'>They go inside the channel you choose, and stay on the main page too.</p>`;
    form.innerHTML = `<p class='eyebrow'>MOVE ${things} TO</p>
      <input class='batch-search' name='search' type='search' autocomplete='off' placeholder='Find a channel, or type a new name' aria-label='Channel'>
      <div class='batch-targets' role='listbox' aria-label='Channels'></div>${nestNote}${footer('MOVE')}`;
    let channels = [];
    try { channels = (await (await fetch('/api/channels')).json()).channels; } catch (error) {}
    const excluded = new Set(kind === 'blocks' ? [channelId] : ids);
    channels = channels.filter((channel) => !excluded.has(String(channel.id)));
    const list = form.querySelector('.batch-targets');
    const search = field('search');
    const submit = form.querySelector('[type=submit]');
    let target = null;
    const choose = (option) => {
      list.querySelectorAll('[role=option]').forEach((other) => other.setAttribute('aria-selected', String(other === option)));
      target = option ? { id: option.dataset.target || '', title: option.dataset.newTitle || '' } : null;
      form.querySelectorAll('[data-new-only]').forEach((element) => { element.hidden = !(target && target.title); });
      submit.disabled = !target;
      submit.textContent = !target ? 'MOVE' : target.title ? `MOVE TO NEW CHANNEL` : `MOVE ${things}`;
    };
    const draw = () => {
      const term = search.value.trim();
      const lower = term.toLowerCase();
      const matches = channels.filter((channel) => !lower || channel.title.toLowerCase().includes(lower));
      const exact = matches.findIndex((channel) => channel.title.toLowerCase() === lower);
      if (exact > 0) matches.unshift(...matches.splice(exact, 1));
      const make = term ? `<button type='button' role='option' class='batch-new' data-new-title='${esc(term)}'><span>NEW CHANNEL</span><strong>${esc(term)}</strong></button>` : '';
      const rows = matches.map((channel) => `<button type='button' role='option' data-target='${channel.id}'><span>${esc((channel.category || 'Uncategorized').toUpperCase())} · ${channel.block_count}</span><strong>${esc(channel.title)}</strong></button>`);
      list.innerHTML = exact >= 0 ? rows[0] + make + rows.slice(1).join('') : make + rows.join('');
      if (!list.innerHTML) list.innerHTML = `<p class='batch-hint'>Type a name to make a new channel.</p>`;
      // Typing finds a channel first; a new one is only picked when nothing matches.
      choose(term ? list.querySelector('[data-target]') || list.querySelector('[role=option]') : null);
    };
    search.addEventListener('input', draw);
    search.addEventListener('keydown', (event) => {
      if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
      event.preventDefault();
      const options = [...list.querySelectorAll('[role=option]')];
      const index = options.findIndex((option) => option.getAttribute('aria-selected') === 'true');
      const next = options[Math.max(0, Math.min(options.length - 1, index + (event.key === 'ArrowDown' ? 1 : -1)))];
      if (next) { choose(next); next.scrollIntoView({ block: 'nearest' }); }
    });
    list.addEventListener('click', (event) => { const option = event.target.closest('[role=option]'); if (option) choose(option); });
    list.addEventListener('dblclick', (event) => { if (event.target.closest('[role=option]')) form.requestSubmit(); });
    draw();
    run = () => {
      if (!target) throw new Error('Choose a channel first.');
      const fields = target.title ? { new_title: target.title } : { target_id: target.id };
      if (kind === 'blocks') Object.assign(fields, { nest: checked('nest'), keep: checked('keep') });
      return post(kind === 'blocks' ? '/move-blocks' : '/move-channels', fields);
    };
  };

  form.addEventListener('click', (event) => { if (event.target.closest('[data-cancel]')) dialog.close(); });
  dialog.addEventListener('click', (event) => { if (event.target === dialog) dialog.close(); });
  dialog.addEventListener('close', () => { form.oninput = null; form.replaceChildren(); run = null; });
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const submit = form.querySelector('[type=submit]');
    const message = form.querySelector('.batch-error');
    submit.disabled = true;
    try {
      await run();
      window.location.reload();
    } catch (error) {
      message.textContent = error.message;
      message.hidden = false;
      submit.disabled = false;
    }
  });
  render();
})();
</script>"""


# The channel page header: the name and description edit in place, the category is a
# picker, and + ADD (or ⌘V anywhere) adds text, links and files.
CHANNEL_SCRIPT = r"""<script>
(() => {
  const heading = document.querySelector('.channel-heading[data-channel-id]');
  if (!heading || readOnly) return;
  const channelId = heading.dataset.channelId;
  const send = async (path, fields) => {
    const response = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, body: new URLSearchParams({ channel_id: channelId, ...fields }) });
    if (!response.ok) {
      const page = new DOMParser().parseFromString(await response.text(), 'text/html');
      throw new Error(page.querySelector('.notice p')?.textContent || 'The archive could not be updated.');
    }
    return response.json();
  };

  // Popovers: one open at a time, closed by a click elsewhere or Escape.
  let openPopover = null;
  const closePopover = () => {
    if (!openPopover) return;
    openPopover.popover.hidden = true;
    openPopover.anchor.setAttribute('aria-expanded', 'false');
    openPopover = null;
  };
  const showPopover = (popover, anchor, place) => {
    if (openPopover && openPopover.popover === popover) { closePopover(); return; }
    closePopover();
    popover.hidden = false;
    anchor.setAttribute('aria-expanded', 'true');
    if (place) place(popover, anchor);
    openPopover = { popover, anchor };
    popover.querySelector('input:not([type=file]), textarea')?.focus();
  };
  document.addEventListener('click', (event) => {
    if (openPopover && !openPopover.popover.contains(event.target) && !openPopover.anchor.contains(event.target)) closePopover();
    const menu = document.querySelector('.channel-menu[open]');
    if (menu && !menu.contains(event.target)) menu.open = false;
  });
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    if (openPopover) { const { anchor } = openPopover; closePopover(); anchor.focus(); }
    document.querySelector('.channel-menu[open]')?.removeAttribute('open');
  });

  // Name and description: edit in place. Return saves, Escape puts the old text back.
  document.querySelectorAll('[data-channel-field]').forEach((field) => {
    if (!field.isContentEditable) return;
    const name = field.dataset.channelField;
    let saved = field.textContent.trim();
    field.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' && (name === 'title' || !event.shiftKey)) { event.preventDefault(); field.blur(); }
      if (event.key === 'Escape') { field.textContent = saved; field.blur(); }
    });
    field.addEventListener('paste', (event) => {
      event.preventDefault();
      document.execCommand('insertText', false, event.clipboardData.getData('text/plain'));
    });
    field.addEventListener('blur', async () => {
      const value = name === 'title' ? field.textContent.replace(/\s+/g, ' ').trim() : field.textContent.trim();
      if (!value) field.textContent = '';
      if (value === saved || (name === 'title' && !value)) { field.textContent = saved; return; }
      try {
        await send('/set-channel', { [name]: value });
        saved = value;
        field.textContent = value;
        if (name === 'title') document.title = `${value} · CHANNEL`;
      } catch (error) {
        field.textContent = saved;
        alert(error.message);
      }
    });
  });

  // Category: pick one, or type a name to make a new one.
  const categoryButton = document.querySelector('[data-category-toggle]');
  const categoryPopover = document.getElementById('category-popover');
  if (categoryButton && categoryPopover) {
    const search = categoryPopover.querySelector('.popover-search');
    const list = categoryPopover.querySelector('.popover-list');
    const options = () => [...list.querySelectorAll('[role=option]')];
    const highlight = (option) => options().forEach((other) => other.classList.toggle('is-active', other === option));
    const filter = () => {
      const term = search.value.trim();
      const lower = term.toLowerCase();
      list.querySelector('.popover-new')?.remove();
      options().forEach((option) => { option.hidden = Boolean(lower) && !option.textContent.toLowerCase().includes(lower); });
      if (term && !options().some((option) => option.dataset.categoryValue.toLowerCase() === lower)) {
        const make = document.createElement('button');
        make.type = 'button';
        make.setAttribute('role', 'option');
        make.className = 'popover-new';
        make.dataset.categoryValue = term;
        make.innerHTML = '<span>NEW CATEGORY</span> ';
        make.append(term);
        list.append(make);
      }
      highlight(term ? options().find((option) => !option.hidden) : null);
    };
    const choose = async (option) => {
      const value = option.dataset.categoryValue;
      try {
        const saved = await send('/set-channel', { category: value });
        categoryButton.querySelector('[data-category-label]').textContent = (saved.category || 'Uncategorized').toUpperCase();
        categoryButton.setAttribute('aria-label', `Category: ${saved.category || 'Uncategorized'}`);
        if (option.classList.contains('popover-new')) { option.classList.remove('popover-new'); option.textContent = value; }
        options().forEach((other) => other.setAttribute('aria-selected', String(other.dataset.categoryValue === saved.category)));
        search.value = '';
        filter();
        closePopover();
        categoryButton.focus();
      } catch (error) { alert(error.message); }
    };
    categoryButton.addEventListener('click', () => showPopover(categoryPopover, categoryButton, (popover, anchor) => {
      const box = anchor.getBoundingClientRect();
      popover.style.top = `${box.bottom + window.scrollY + 8}px`;
      popover.style.left = `${Math.max(16, Math.min(box.left + window.scrollX, document.documentElement.clientWidth - popover.offsetWidth - 16))}px`;
    }));
    search.addEventListener('input', filter);
    search.addEventListener('keydown', (event) => {
      const visible = options().filter((option) => !option.hidden);
      const index = visible.findIndex((option) => option.classList.contains('is-active'));
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        const next = visible[Math.max(0, Math.min(visible.length - 1, index + (event.key === 'ArrowDown' ? 1 : -1)))];
        highlight(next);
        next?.scrollIntoView({ block: 'nearest' });
      } else if (event.key === 'Enter' && visible[Math.max(0, index)]) {
        event.preventDefault();
        choose(visible[Math.max(0, index)]);
      }
    });
    list.addEventListener('click', (event) => { const option = event.target.closest('[role=option]'); if (option) choose(option); });
  }

  // + ADD: a lone link becomes a link block, other text a text block, files become blocks.
  const addButton = document.querySelector('[data-add-toggle]');
  const addPopover = document.getElementById('add-popover');
  const upload = async (files) => {
    let added = 0;
    for (const file of files) {
      const form = new FormData();
      form.append('channel_id', channelId);
      form.append('file', file, file.name || 'pasted');
      if ((await fetch('/upload-file', { method: 'POST', body: form })).ok) added += 1;
    }
    if (!added) throw new Error('The files could not be added.');
  };
  if (addButton && addPopover) {
    const form = addPopover.querySelector('[data-add-form]');
    const text = form.elements.text;
    const message = form.querySelector('.batch-error');
    const run = async (work) => {
      message.hidden = true;
      form.querySelectorAll('button').forEach((button) => { button.disabled = true; });
      try { await work(); window.location.reload(); }
      catch (error) { message.textContent = error.message; message.hidden = false; form.querySelectorAll('button').forEach((button) => { button.disabled = false; }); }
    };
    addButton.addEventListener('click', () => showPopover(addPopover, addButton));
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      if (!text.value.trim()) { text.focus(); return; }
      run(() => send('/add-block', { text: text.value }));
    });
    text.addEventListener('keydown', (event) => { if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) form.requestSubmit(); });
    form.querySelector('[data-add-file]').addEventListener('change', (event) => { if (event.target.files.length) run(() => upload([...event.target.files])); });
  }
  // ⌘V on the page (not in a field) adds what's on the clipboard to this channel.
  document.addEventListener('paste', async (event) => {
    if (!modal.hidden || document.querySelector('dialog[open]') || event.target.closest('input, textarea, [contenteditable]')) return;
    const files = [...event.clipboardData.files];
    const pasted = event.clipboardData.getData('text/plain');
    if (!files.length && !pasted.trim()) return;
    event.preventDefault();
    document.body.classList.add('is-adding');
    try {
      if (files.length) await upload(files); else await send('/add-block', { text: pasted });
      window.location.reload();
    } catch (error) {
      document.body.classList.remove('is-adding');
      alert(error.message);
    }
  });

  // Delete lives in the ⋯ menu and asks first.
  const deleteDialog = document.getElementById('delete-channel-dialog');
  document.querySelector('[data-delete-channel]')?.addEventListener('click', () => {
    document.querySelector('.channel-menu').open = false;
    deleteDialog.showModal();
    deleteDialog.querySelector('[data-dialog-cancel]').focus();
  });
  deleteDialog?.addEventListener('click', (event) => { if (event.target === deleteDialog || event.target.closest('[data-dialog-cancel]')) deleteDialog.close(); });
})();
</script>"""


# Zoom and pan the image in the post modal. At 100% it sits in the post as usual; zoomed,
# its box fills the window and the picture is moved and scaled inside it.
ZOOM_SCRIPT = r"""<script>
const modalZoom = (() => {
  const controls = modal.querySelector('.modal-zoom');
  const level = controls.querySelector('[data-zoom="reset"]');
  // Set while zoomed: the image and its box, its size at 100%, its top left corner and scale.
  let view = null;
  let pinch = null;
  let drag = null;
  let dragged = false;
  let gestureStart = 1;
  const pointers = new Map();
  const picture = () => modalContent.querySelector('.block-visual img');
  const scaleNow = () => (view ? view.scale : 1);
  const clamp = (value, low, high) => Math.min(high, Math.max(low, value));

  // Where the picture itself is drawn, without the bars object-fit leaves around it.
  const drawn = (image) => {
    const box = image.getBoundingClientRect();
    const fit = Math.min(box.width / image.naturalWidth, box.height / image.naturalHeight);
    const width = image.naturalWidth * fit;
    const height = image.naturalHeight * fit;
    return { left: box.left + (box.width - width) / 2, top: box.top + (box.height - height) / 2, width, height };
  };
  // The scale that shows the file pixel for pixel, and the most you can zoom to.
  const nativeScale = (image) => image.naturalWidth / (view ? view.width : drawn(image).width);
  const maxScale = (image) => Math.max(8, nativeScale(image));

  // Puts the picture back in the post. Returns false if it was there already.
  const collapse = () => {
    level.textContent = '100%';
    if (!view) return false;
    view.image.removeAttribute('style');
    view.stage.classList.remove('zoom-stage', 'zoom-animate');
    view.spacer.remove();
    modal.classList.remove('is-zoomed');
    view = null;
    return true;
  };
  // Back to 100%, forgetting any gesture in progress.
  const reset = () => {
    pinch = drag = null;
    pointers.clear();
    return collapse();
  };

  const expand = () => {
    const image = picture();
    const start = drawn(image);
    const stage = image.closest('.block-visual');
    // Holds the post's height while the picture's box is out of the flow.
    const spacer = document.createElement('div');
    spacer.style.height = `${stage.offsetHeight}px`;
    stage.before(spacer);
    stage.classList.add('zoom-stage');
    modal.classList.add('is-zoomed');
    const box = stage.getBoundingClientRect();
    view = { image, stage, spacer, width: start.width, height: start.height, x: start.left - box.left, y: start.top - box.top, scale: 1 };
    image.style.width = `${view.width}px`;
    image.style.height = `${view.height}px`;
    apply(false);
    image.getBoundingClientRect(); // lays out the starting position, so a transition begins there
  };

  // Keeps the picture inside the window when it's smaller, and covering it when it's larger.
  const apply = (animate) => {
    const spaceX = view.stage.clientWidth - view.width * view.scale;
    const spaceY = view.stage.clientHeight - view.height * view.scale;
    view.x = clamp(view.x, Math.min(0, spaceX), Math.max(0, spaceX));
    view.y = clamp(view.y, Math.min(0, spaceY), Math.max(0, spaceY));
    view.stage.classList.toggle('zoom-animate', animate);
    view.image.style.transform = `translate(${view.x}px, ${view.y}px) scale(${view.scale})`;
    level.textContent = `${Math.round(view.scale * 100)}%`;
  };

  // Zooms so the point of the picture under (clientX, clientY) stays there.
  const zoomTo = (scale, clientX, clientY, animate = false) => {
    const image = picture();
    if (!image || !image.naturalWidth) return;
    const next = Math.min(scale, maxScale(image));
    if (next <= 1.001) { collapse(); return; }
    if (!view) {
      // From 100% the point is kept on the picture, so it can't be zoomed away.
      const start = drawn(image);
      clientX = clamp(clientX, start.left, start.left + start.width);
      clientY = clamp(clientY, start.top, start.top + start.height);
      expand();
    }
    const box = view.stage.getBoundingClientRect();
    const ratio = next / view.scale;
    view.x = clientX - box.left - (clientX - box.left - view.x) * ratio;
    view.y = clientY - box.top - (clientY - box.top - view.y) * ratio;
    view.scale = next;
    apply(animate);
  };
  const zoomBy = (factor) => zoomTo(scaleNow() * factor, window.innerWidth / 2, window.innerHeight / 2, true);

  // A click goes between 100% and the file's own pixels (2x for a small one), centred on the click.
  const toggle = (clientX, clientY) => {
    const image = picture();
    if (view) { reset(); return; }
    if (!image.naturalWidth) return;
    const start = drawn(image);
    const u = clamp((clientX - start.left) / start.width, 0, 1);
    const v = clamp((clientY - start.top) / start.height, 0, 1);
    const native = nativeScale(image);
    expand();
    view.scale = Math.min(native > 1.2 ? native : 2, maxScale(image));
    view.x = view.stage.clientWidth / 2 - u * view.width * view.scale;
    view.y = view.stage.clientHeight / 2 - v * view.height * view.scale;
    apply(true);
  };

  const refresh = () => { controls.hidden = !picture(); };

  controls.addEventListener('click', (event) => {
    const button = event.target.closest('[data-zoom]');
    if (!button) return;
    if (button.dataset.zoom === 'in') zoomBy(1.5);
    else if (button.dataset.zoom === 'out') zoomBy(1 / 1.5);
    else reset();
  });
  modalContent.addEventListener('click', (event) => {
    const onImage = event.target.closest('.block-visual img');
    if (!onImage && !(view && view.stage.contains(event.target))) return;
    // Also stops the source link around the picture from opening.
    event.preventDefault();
    event.stopPropagation();
    if (!dragged) toggle(event.clientX, event.clientY);
    dragged = false;
  });
  // A preview that can't load removes itself, and the buttons go with it.
  modalContent.addEventListener('error', () => setTimeout(() => { if (view && !view.image.isConnected) reset(); refresh(); }), true);
  modalContent.addEventListener('dragstart', (event) => { if (event.target.closest('.block-visual img')) event.preventDefault(); });

  // One pointer drags a zoomed picture, two fingers pinch it.
  const spread = () => {
    const [a, b] = [...pointers.values()];
    return { distance: Math.hypot(a.x - b.x, a.y - b.y) || 1, x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
  };
  modalContent.addEventListener('pointerdown', (event) => {
    if (event.button !== 0 || !(event.target.closest('.block-visual img') || (view && view.stage.contains(event.target)))) return;
    if (event.isPrimary) { pointers.clear(); dragged = false; }
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (pointers.size === 2) {
      drag = null;
      dragged = true;
      pinch = { ...spread(), scale: scaleNow() };
    } else {
      drag = { x: event.clientX, y: event.clientY, lastX: event.clientX, lastY: event.clientY };
    }
  });
  window.addEventListener('pointermove', (event) => {
    const point = pointers.get(event.pointerId);
    if (!point) return;
    point.x = event.clientX;
    point.y = event.clientY;
    if (pinch && pointers.size === 2) {
      const now = spread();
      if (view) { view.x += now.x - pinch.x; view.y += now.y - pinch.y; }
      zoomTo(pinch.scale * now.distance / pinch.distance, now.x, now.y);
      pinch = { distance: pinch.distance, scale: pinch.scale, x: now.x, y: now.y };
    } else if (drag) {
      if (Math.hypot(event.clientX - drag.x, event.clientY - drag.y) > 4) dragged = true;
      if (view && dragged) {
        view.x += event.clientX - drag.lastX;
        view.y += event.clientY - drag.lastY;
        apply(false);
      }
      drag.lastX = event.clientX;
      drag.lastY = event.clientY;
    }
  });
  const release = (event) => {
    if (!pointers.delete(event.pointerId)) return;
    if (pointers.size < 2) pinch = null;
    drag = null;
    // The finger left after a pinch carries on dragging.
    const [rest] = pointers.values();
    if (rest) drag = { x: rest.x, y: rest.y, lastX: rest.x, lastY: rest.y };
  };
  window.addEventListener('pointerup', release);
  window.addEventListener('pointercancel', release);

  // Trackpad pinch (Chrome, Firefox) and ctrl or ⌘ with the wheel zoom; the wheel alone pans when zoomed.
  modal.addEventListener('wheel', (event) => {
    const zooming = event.ctrlKey || event.metaKey;
    if (!picture() || (!zooming && !view)) return;
    event.preventDefault();
    const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? window.innerHeight : 1;
    if (zooming) {
      zoomTo(scaleNow() * Math.exp(-clamp(event.deltaY * unit, -30, 30) * 0.01), event.clientX, event.clientY);
    } else {
      view.x -= event.deltaX * unit;
      view.y -= event.deltaY * unit;
      apply(false);
    }
  }, { passive: false });
  // Trackpad pinch in Safari and the Mac app. Touch screens pinch through the pointer events above.
  for (const type of ['gesturestart', 'gesturechange', 'gestureend']) {
    modal.addEventListener(type, (event) => {
      if (!picture()) return;
      event.preventDefault();
      if (pointers.size) return;
      if (type === 'gesturestart') gestureStart = scaleNow();
      else if (type === 'gesturechange') zoomTo(gestureStart * event.scale, event.clientX, event.clientY);
    });
  }
  document.addEventListener('keydown', (event) => {
    if (modal.hidden || !picture() || event.metaKey || event.ctrlKey || event.target.closest('input, textarea, select, [contenteditable]')) return;
    if (event.key === '+' || event.key === '=') zoomBy(1.5);
    else if (event.key === '-') zoomBy(1 / 1.5);
    else if (event.key === '0') reset();
    else return;
    event.preventDefault();
  });
  window.addEventListener('resize', reset);
  return { reset, refresh };
})();
</script>"""


# "/" jumps to the search field in the top bar.
SEARCH_SCRIPT = r"""<script>
document.addEventListener('keydown', (event) => {
  if (event.key !== '/' || event.metaKey || event.ctrlKey || !modal.hidden || document.querySelector('dialog[open]') || event.target.closest('input, textarea, select, [contenteditable]')) return;
  event.preventDefault();
  const field = document.getElementById('global-search');
  field.focus();
  field.select();
});
</script>"""


# Artworks from museums on the search page: loaded after the archive's own results, opened
# in the post modal, and saved to a channel from there.
MUSEUM_SCRIPT = r"""<script>
const showResults = document.getElementById('show-results');
if (showResults) {
  const status = showResults.querySelector('.museum-status');
  const grid = showResults.querySelector('.show-grid');
  const more = showResults.querySelector('.museum-more');
  fetch(`/show-search?${new URLSearchParams({ q: showResults.dataset.query })}`).then((response) => response.json()).then((answer) => {
    status.textContent = answer.status;
    grid.innerHTML = answer.cards;
    more.hidden = grid.children.length <= 12;
    more.textContent = `SHOW ALL ${grid.children.length}`;
    more.addEventListener('click', () => { grid.classList.add('is-open'); more.hidden = true; });
  }).catch(() => { status.textContent = 'Could not reach Contemporary Art Library. Check the internet connection and search again.'; });
}
// A picture among the exhibitions opens in the modal, with its exhibition underneath:
// the details and every picture. The arrows then step through that exhibition.
const placeShow = (block) => {
  const { blocks, section } = openedShow;
  modalContent.append(section);
  section.querySelectorAll('.show-thumbs button').forEach((button, index) => button.toggleAttribute('aria-current', blocks[index] === block));
  modal.querySelector('.modal-panel').scrollTop = 0;
};
const showSection = (page, blocks, address) => {
  const section = document.createElement('section');
  section.className = 'modal-show';
  section.innerHTML = "<p class='eyebrow'>EXHIBITION</p><h2></h2><div class='show-facts'></div><p class='block-channels'><a>OPEN AS A PAGE</a></p><div class='show-thumbs'></div>";
  section.querySelector('h2').textContent = page.querySelector('.hero h1').textContent;
  section.querySelector('.show-facts').append(...[...page.querySelectorAll('.hero h1 ~ p')].filter((line) => line.textContent && !line.matches('.block-channels')).map((line) => document.importNode(line, true)));
  section.querySelector('a').href = address;
  blocks.forEach((block, index) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.setAttribute('aria-label', `Picture ${index + 1} of ${blocks.length}`);
    const image = new Image();
    image.loading = 'lazy';
    image.referrerPolicy = 'no-referrer';
    image.alt = '';
    image.src = block.querySelector('img').getAttribute('src');
    button.append(image);
    button.addEventListener('click', () => openBlock(block));
    section.querySelector('.show-thumbs').append(button);
  });
  return section;
};
const openShow = async (card) => {
  const cover = card.querySelector('img').getAttribute('src');
  // The clicked picture shows at once, while the exhibition is fetched.
  const waiting = document.createElement('article');
  waiting.className = 'block';
  waiting.innerHTML = "<div class='block-visual'><img alt='' referrerpolicy='no-referrer'></div><p class='museum-artist'></p><p class='museum-details' role='status'>Opening the exhibition…</p>";
  waiting.querySelector('img').src = cover;
  waiting.querySelector('.museum-artist').textContent = card.querySelector('strong').textContent;
  const opening = { blocks: [waiting] };
  openedShow = opening;
  currentBlock = waiting;
  showClone(waiting);
  try {
    const response = await fetch(card.href);
    if (!response.ok) throw new Error();
    const page = new DOMParser().parseFromString(await response.text(), 'text/html');
    const blocks = [...page.querySelectorAll('.museum-work')].map((block) => document.importNode(block, true));
    if (!blocks.length) throw new Error();
    if (openedShow !== opening) return; // closed, or another one opened, in the meantime
    // The cover is one of the pictures; the Library numbers them in the address.
    const number = (address) => (address.match(/\/image\/(\d+)\//) || [])[1];
    const first = blocks.find((block) => number(block.querySelector('img').getAttribute('src')) === number(cover)) || blocks[0];
    openedShow = { blocks, section: showSection(page, blocks, card.href) };
    openBlock(first);
  } catch (error) {
    if (openedShow === opening) waiting.querySelector('.museum-details').textContent = 'Could not open the exhibition. Try again in a moment.';
  }
};
document.addEventListener('click', (event) => {
  const card = event.target.closest('.show-card');
  // With ⌘, shift or ctrl it's an ordinary link to the exhibition's page.
  if (!card || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  openShow(card);
});
const museumResults = document.getElementById('museum-results');
const loadMuseums = async (page = 1, tries = 0) => {
  const status = museumResults.querySelector('.museum-status');
  try {
    const response = await fetch(`/museum-search?${new URLSearchParams({ q: museumResults.dataset.query, page })}`);
    if (!response.ok) throw new Error();
    const answer = await response.json();
    if (page === 1) museumResults.querySelector('.museum-artists').innerHTML = answer.artists;
    const grid = museumResults.querySelector('.block-grid');
    if (page === 1) grid.innerHTML = answer.cards; else grid.insertAdjacentHTML('beforeend', answer.cards);
    status.textContent = answer.status;
    const more = museumResults.querySelector('.museum-more');
    more.hidden = !answer.more;
    more.disabled = false;
    more.onclick = () => { more.disabled = true; loadMuseums(page + 1); };
    // MoMA's list is still downloading: look again until it's there, unless you've gone on.
    if (answer.waiting && page === 1 && tries < 40) setTimeout(() => { if (modal.hidden && more.onclick) loadMuseums(1, tries + 1); else setTimeout(() => loadMuseums(1, tries + 1), 5000); }, 5000);
  } catch (error) {
    status.textContent = 'Could not reach the museums. Check the internet connection and search again.';
    museumResults.querySelector('.museum-more').disabled = false;
  }
};
if (museumResults) loadMuseums();
// Under an opened museum work: choose a channel to save it to.
const museumSaver = (block) => {
  const form = document.createElement('form');
  form.className = 'museum-save';
  if (readOnly) return form;
  form.innerHTML = `<label>SAVE TO <select required aria-label='Channel'><option value=''>Choose a channel</option></select></label><button type='submit'>SAVE</button><p role='status'></p>`;
  const select = form.querySelector('select');
  const status = form.querySelector('p');
  form.addEventListener('keydown', (event) => { if (event.key !== 'Escape') event.stopPropagation(); });
  fetch('/api/channels').then((response) => response.json()).then(({ channels }) => {
    for (const channel of channels) select.append(new Option(channel.title || channel.slug || 'Untitled channel', channel.id));
    const last = sessionStorage.getItem('museum-channel');
    if (last && channels.some((channel) => String(channel.id) === last)) select.value = last;
  }).catch(() => { status.textContent = 'Could not load your channels.'; });
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = form.querySelector('button');
    button.disabled = true;
    status.textContent = 'Saving…';
    try {
      const response = await fetch('/save-artwork', { method: 'POST', body: new URLSearchParams({ key: block.dataset.museum, channel_id: select.value }) });
      const answer = await response.json();
      status.textContent = answer.message;
      if (answer.saved) {
        sessionStorage.setItem('museum-channel', select.value);
        block.querySelector('.museum-saved').innerHTML = answer.saved;
      }
    } catch (error) { status.textContent = 'Could not save. Try again.'; }
    button.disabled = false;
  });
  return form;
};
</script>"""


# Filled in by the Mac app through window.channelUpdate, see layout().
UPDATE_PAGE = """<section id='update-page'><a class='back' href='/'>← BACK</a><div class='channel-heading'><p class='update-installed' data-update='installed'></p><h1>Update</h1><p class='update-detail' data-update='detail' role='status'></p></div>
<ul class='update-list' data-update='changes'></ul>
<div class='update-actions'><button type='button' class='new-channel' data-update='start' hidden>Update now</button><button type='button' class='new-channel is-quiet' data-update='check'>Check again</button></div>
<ol class='update-list update-steps' data-update='steps' hidden></ol>
<details class='update-log' data-update='details' hidden><summary>Details</summary><pre data-update='log'></pre></details></section>"""


def layout(title: str, body: str, query: str = "", action: str = "") -> str:
    """The page around `body`. `action` is a page's own button at the end of the top bar."""
    return f"""<!doctype html><html lang='en'><head><meta charset='utf-8'>
<meta name='viewport' content='width=device-width,initial-scale=1'>
<title>{esc(title)} · CHANNEL</title><link rel='stylesheet' href='/style.css'></head>
<body><header class='topbar'><a class='wordmark' href='/'>CHANNEL</a><form class='top-search' method='get' action='/search' role='search'><label class='sr-only' for='global-search'>Search channels, artists and artworks</label><input id='global-search' name='q' type='search' value='{esc(query)}' placeholder='Search channels, artists, artworks' autocomplete='off'></form><nav class='main-nav'>{f"<a href='{HUB_URL}'>Innercity ↗</a>" if ONLINE else ""}<a class='update-button' id='update-button' href='/update' hidden></a>{action}</nav></header>
<main>{body}</main><div class='modal' id='post-modal' hidden role='dialog' aria-modal='true' aria-label='Post detail'>
<div class='modal-backdrop' data-close-modal></div><section class='modal-panel'>
<button class='modal-close' type='button' data-close-modal aria-label='Close post'>CLOSE ×</button>
<div class='modal-zoom' role='group' aria-label='Image zoom' hidden><button type='button' data-zoom='out'>−</button><button type='button' data-zoom='reset' title='Reset zoom' aria-live='polite'>100%</button><button type='button' data-zoom='in'>+</button></div>
<div id='modal-content'></div></section></div>
<script>
// Update button and page: only inside the Mac app, which answers through window.channelUpdate.
// The button shows when there is something to update. “Update CHANNEL…” in the CHANNEL menu always opens the page.
const updateButton = document.getElementById('update-button');
const updatePage = document.getElementById('update-page');
const appBridge = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.channel;
if (updateButton && appBridge) {{
  window.channelUpdate = (update) => {{
    const busy = ['updating', 'restarting'].includes(update.state);
    updateButton.dataset.state = update.state;
    updateButton.hidden = !busy && !['available', 'failed'].includes(update.state);
    updateButton.textContent = busy ? 'Updating…' : update.state === 'failed' ? 'Update stopped' : `Update · ${{update.count}} new`;
    if (updatePage) showUpdate(update, busy);
  }};
  const part = (name) => updatePage.querySelector(`[data-update="${{name}}"]`);
  const items = (texts) => texts.map((text) => Object.assign(document.createElement('li'), {{ textContent: text }}));
  const showUpdate = (update, busy) => {{
    const failed = update.state === 'failed';
    part('installed').textContent = update.installed;
    part('detail').textContent = update.detail;
    part('changes').replaceChildren(...items(update.changes));
    part('start').hidden = !failed && (update.state !== 'available' || update.dirty);
    part('start').textContent = failed ? 'Try again' : 'Update now';
    part('check').hidden = busy;
    part('check').disabled = update.state === 'checking';
    const at = update.state === 'restarting' ? 3 : update.step;
    const steps = items(['Get the latest code', 'Build the new version', 'Check it', 'Restart']);
    steps.forEach((step, index) => {{ step.dataset.state = index < at ? 'done' : index > at ? '' : failed ? 'failed' : 'now'; }});
    part('steps').hidden = !busy && !failed;
    part('steps').replaceChildren(...steps);
    part('details').hidden = !update.log;
    part('log').textContent = update.log;
    if (failed) part('details').open = true;
  }};
  if (updatePage) {{
    part('start').addEventListener('click', () => appBridge.postMessage({{ action: 'update' }}));
    part('check').addEventListener('click', () => appBridge.postMessage({{ action: 'check' }}));
  }}
  appBridge.postMessage({{ action: 'status' }});
}} else if (updatePage) {{
  updatePage.querySelector('[data-update="check"]').hidden = true;
  updatePage.querySelector('[data-update="detail"]').textContent = 'Updates run in the Mac app.';
}}
const readOnly = {'true' if READ_ONLY else 'false'};
const modal = document.getElementById('post-modal');
const modalContent = document.getElementById('modal-content');
// The exhibition shown under the open picture: {{ blocks, section }}, or null.
let openedShow = null;
const closeModal = () => {{ openedShow = null; modalZoom.reset(); modalContent.querySelector(':focus')?.blur(); modal.hidden = true; modalContent.replaceChildren(); document.body.classList.remove('modal-open'); }};
document.addEventListener('click', (event) => {{
  const close = event.target.closest('[data-close-modal]');
  if (close) {{ closeModal(); return; }}
  const categoryLink = event.target.closest('[data-category-link]');
  if (categoryLink) {{ event.preventDefault(); window.location.assign(categoryLink.dataset.categoryUrl); return; }}
  if (event.target.closest('#modal-content')) return;
  const block = event.target.closest('.block');
  if (!block || event.target.closest('a, button, form')) return;
  openBlock(block);
}});
let currentBlock = null;
const openBlock = (block) => {{
  currentBlock = block;
  if (openedShow && !openedShow.blocks.includes(block)) openedShow = null;
  const clone = block.cloneNode(true);
  // A draggable clone would start a drag instead of letting you select text in the fields.
  clone.removeAttribute('draggable');
  clone.removeAttribute('data-draggable-block');
  const sourceTypes = ['image', 'link', 'text', 'embed'];
  const visual = clone.querySelector('.block-visual');
  if (clone.dataset.source && visual && sourceTypes.includes(clone.dataset.type)) {{
    const source = document.createElement('a');
    source.href = clone.dataset.source;
    source.target = '_blank';
    source.rel = 'noreferrer';
    source.className = 'modal-source';
    while (visual.firstChild) source.append(visual.firstChild);
    visual.append(source);
  }}
  if (block.dataset.download) {{
    const download = document.createElement('a');
    download.className = 'modal-download';
    download.href = block.dataset.download;
    download.download = '';
    download.textContent = 'DOWNLOAD ↓';
    clone.querySelector('.block-visual').append(download);
  }}
  if (block.dataset.museum) clone.append(museumSaver(block));
  else clone.append(titleEditor(block, clone), linkEditor(block), noteEditor(block, clone));
  showClone(clone);
  if (openedShow) placeShow(block);
  // The grid thumbnail shows instantly; the full image replaces it once decoded.
  const image = clone.querySelector('img[data-full]');
  if (image) {{
    image.removeAttribute('loading');
    loadFull(image.dataset.full).then((full) => {{ if (currentBlock === block && full) image.src = full.src; }});
  }}
  const blocks = visibleBlocks();
  const index = blocks.indexOf(block);
  for (const neighbour of [blocks[index + 1], blocks[index - 1]]) {{
    const next = neighbour && neighbour.querySelector('img[data-full]');
    if (next) loadFull(next.dataset.full);
  }}
}};
// The name and note are edited in the modal and saved as you type.
const saveField = (path, block, body) => fetch(path, {{ method: 'POST', headers: {{ 'Content-Type': 'application/x-www-form-urlencoded' }}, body: new URLSearchParams({{ block_id: block.dataset.blockId, ...body }}) }});
const autosave = (field, save) => {{
  let pending = null;
  field.addEventListener('input', () => {{ clearTimeout(pending); pending = setTimeout(save, 600); }});
  field.addEventListener('blur', () => {{ clearTimeout(pending); save(); }});
  field.addEventListener('keydown', (event) => event.stopPropagation());
}};
const titleEditor = (block, clone) => {{
  const stored = block.querySelector('h3');
  clone.querySelector('h3')?.remove();
  const editor = document.createElement('input');
  editor.className = 'modal-title';
  editor.type = 'text';
  editor.placeholder = readOnly ? 'Names are read-only' : 'Untitled';
  editor.setAttribute('aria-label', 'Name');
  editor.value = stored ? stored.textContent : '';
  editor.readOnly = readOnly;
  if (!readOnly) autosave(editor, () => {{
    const title = editor.value.trim();
    if (stored) stored.textContent = title;
    saveField('/set-title', block, {{ title }});
  }});
  return editor;
}};
const linkEditor = (block) => {{
  const editor = document.createElement('input');
  editor.className = 'modal-link';
  editor.type = 'url';
  editor.placeholder = readOnly ? 'Links are read-only' : 'Add a link';
  editor.setAttribute('aria-label', 'Link');
  editor.value = block.dataset.source || '';
  editor.readOnly = readOnly;
  if (!readOnly) autosave(editor, async () => {{
    const response = await saveField('/set-source', block, {{ source_url: editor.value.trim() }});
    if (!response.ok) return;
    const {{ source_url: link }} = await response.json();
    if (document.activeElement !== editor) editor.value = link;
    if (link) block.dataset.source = link; else delete block.dataset.source;
    const meta = block.querySelector('.block-meta');
    let anchor = meta && meta.querySelector('a');
    if (link && meta && !anchor) {{
      anchor = document.createElement('a');
      anchor.target = '_blank';
      anchor.rel = 'noreferrer';
      anchor.textContent = 'SOURCE ↗';
      meta.append(anchor);
    }}
    if (anchor) {{ if (link) anchor.href = link; else anchor.remove(); }}
  }});
  return editor;
}};
// Each block carries a note, edited in the modal and saved as you type.
const noteEditor = (block, clone) => {{
  const stored = block.querySelector('.block-note');
  clone.querySelector('.block-note')?.remove();
  const editor = document.createElement('textarea');
  editor.className = 'modal-note';
  editor.rows = 2;
  editor.placeholder = readOnly ? 'Notes are read-only' : 'Add a note';
  editor.setAttribute('aria-label', 'Note');
  editor.value = stored ? stored.textContent : '';
  editor.readOnly = readOnly;
  if (readOnly) return editor;
  autosave(editor, () => {{
    const note = editor.value.trim();
    if (stored) {{ stored.textContent = note; stored.hidden = !note; }}
    saveField('/set-note', block, {{ note }});
  }});
  return editor;
}};
const fullImages = new Map();
const loadFull = (url) => {{
  if (!fullImages.has(url)) {{
    const full = new Image();
    const loaded = new Promise((resolve) => {{ full.onload = () => resolve(full); full.onerror = () => resolve(null); }});
    full.src = url;
    // Prefer a decoded image, but never wait on decode() for long (it stalls in background windows).
    fullImages.set(url, loaded.then((image) => image && Promise.race([image.decode().catch(() => {{}}), new Promise((resolve) => setTimeout(resolve, 250))]).then(() => image)));
    if (fullImages.size > 12) fullImages.delete(fullImages.keys().next().value);
  }}
  return fullImages.get(url);
}};
// The Mac app asks which channel sits under a dropped file.
window.channelAt = (x, y) => {{
  const element = document.elementFromPoint(x, y);
  const target = (element && element.closest('[data-drop-channel]')) || pageChannel;
  return target ? target.dataset.dropChannel : '';
}};
const visibleBlocks = () => openedShow ? openedShow.blocks : [...document.querySelectorAll('main .block')].filter((block) => block.offsetParent !== null);
const showClone = (clone) => {{
  modalZoom.reset();
  modalContent.replaceChildren(clone);
  modalZoom.refresh();
  modal.hidden = false;
  document.body.classList.add('modal-open');
  modal.querySelector('.modal-close').focus();
}};
const stepModal = (direction) => {{
  const blocks = visibleBlocks();
  const next = blocks[blocks.indexOf(currentBlock) + direction];
  if (next) openBlock(next);
}};
document.addEventListener('keydown', (event) => {{
  if (modal.hidden) return;
  // Escape undoes the zoom first, then closes.
  if (event.key === 'Escape' && !modalZoom.reset()) closeModal();
  if (event.key === 'ArrowRight') {{ event.preventDefault(); stepModal(1); }}
  if (event.key === 'ArrowLeft') {{ event.preventDefault(); stepModal(-1); }}
}});
document.addEventListener('dragstart', (event) => {{
  const channel = event.target.closest('[data-draggable-channel]');
  if (channel) {{
    event.dataTransfer.effectAllowed = 'copy';
    event.dataTransfer.setData('application/x-archive-channel', channel.dataset.draggableChannel);
    document.body.classList.add('dragging');
    return;
  }}
  const block = event.target.closest('[data-draggable-block]');
  if (!block) return;
  event.dataTransfer.effectAllowed = 'copy';
  event.dataTransfer.setData('text/plain', block.dataset.blockId);
  document.body.classList.add('dragging');
}});
document.addEventListener('dragend', () => document.body.classList.remove('dragging'));
// On a channel page, files dropped anywhere outside another drop target go into this channel.
const pageChannel = document.querySelector('.block-grid[data-drop-channel]');
const dropTarget = (event) => event.target.closest('[data-drop-channel]') || (event.dataTransfer.types.includes('Files') ? pageChannel : null);
const endPageDrop = () => {{ document.body.classList.remove('page-drop'); if (pageChannel) pageChannel.classList.remove('drop-ready'); }};
document.addEventListener('dragover', (event) => {{
  if (event.dataTransfer.types.includes('Files')) event.preventDefault();
  const target = dropTarget(event);
  document.body.classList.toggle('page-drop', Boolean(target) && target === pageChannel && event.dataTransfer.types.includes('Files'));
  if (!target) return;
  event.preventDefault();
  if (target !== pageChannel) target.classList.add('drop-ready');
}});
document.addEventListener('dragleave', (event) => {{
  if (!event.relatedTarget) endPageDrop();
  const target = event.target.closest('[data-drop-channel]');
  if (target && !target.contains(event.relatedTarget)) target.classList.remove('drop-ready');
}});
document.addEventListener('drop', async (event) => {{
  const target = dropTarget(event);
  endPageDrop();
  if (event.dataTransfer.files.length) event.preventDefault();
  if (!target) return;
  event.preventDefault();
  target.classList.remove('drop-ready');
  if (event.dataTransfer.files.length) {{
    let uploaded = 0;
    for (const [index, file] of [...event.dataTransfer.files].entries()) {{
    if (!file.type.startsWith('image/')) continue;
    let fileHandle = null;
    const droppedItem = event.dataTransfer.items[index];
    if (droppedItem && droppedItem.getAsFileSystemHandle) {{
      try {{
        fileHandle = await droppedItem.getAsFileSystemHandle();
        if (fileHandle && fileHandle.requestPermission) {{
          const permission = await fileHandle.requestPermission({{ mode: 'readwrite' }});
          if (permission !== 'granted') fileHandle = null;
        }}
      }} catch (error) {{
        fileHandle = null;
      }}
    }}
    const form = new FormData();
    form.append('channel_id', target.dataset.dropChannel);
    form.append('image', file, file.name);
    const response = await fetch('/upload-image', {{ method: 'POST', body: form }});
    if (response.ok) {{
      uploaded += 1;
      if (fileHandle && fileHandle.remove) {{
        try {{ await fileHandle.remove(); }} catch (error) {{}}
      }}
    }}
    }}
    if (!uploaded) {{ alert('No image files were added.'); return; }}
    window.location.reload();
  }} else if (event.dataTransfer.types.includes('application/x-archive-channel')) {{
    const channelId = event.dataTransfer.getData('application/x-archive-channel');
    if (channelId === target.dataset.dropChannel) return;
    const response = await fetch('/connect-channel', {{ method: 'POST', headers: {{ 'Content-Type': 'application/x-www-form-urlencoded' }}, body: new URLSearchParams({{ source_id: channelId, channel_id: target.dataset.dropChannel }}) }});
    if (response.ok) window.location.reload(); else alert('Could not add the channel.');
  }} else {{
    const blockId = event.dataTransfer.getData('text/plain');
    if (!/^-?\\d+$/.test(blockId)) return;
    const response = await fetch('/connect-block', {{ method: 'POST', headers: {{ 'Content-Type': 'application/x-www-form-urlencoded' }}, body: new URLSearchParams({{ block_id: blockId, channel_id: target.dataset.dropChannel }}) }});
    if (response.ok) window.location.reload(); else alert('Could not add the block.');
  }}
}});
// A channel shows its blocks large, small, stacked or A–Z. A cookie remembers the choice,
// so the server renders the page that way next time.
const blockGrid = document.querySelector('.block-grid[data-view]');
document.querySelectorAll('[data-view-option]').forEach((button, index, buttons) => {{
  button.addEventListener('click', () => {{
    const view = button.dataset.viewOption;
    const reorder = (view === 'abc') !== (blockGrid.dataset.view === 'abc');
    document.cookie = `block_view=${{view}}; path=/; max-age=31536000; SameSite=Lax`;
    // The server sorts the blocks, so going into or out of A–Z reloads the page.
    if (reorder) {{ window.location.reload(); return; }}
    blockGrid.dataset.view = view;
    buttons.forEach((other) => other.setAttribute('aria-pressed', String(other === button)));
  }});
}});
// On the main page the search field filters the channels while you type; Enter searches everything.
const channelGrid = document.querySelector('.channel-grid[data-select-kind="channels"]');
if (channelGrid) {{
  const field = document.getElementById('global-search');
  const cards = [...channelGrid.querySelectorAll('.channel-card')];
  const none = document.getElementById('no-match');
  const filter = () => {{
    const term = field.value.trim().toLowerCase();
    cards.forEach((card) => {{ card.hidden = Boolean(term) && !card.textContent.toLowerCase().includes(term); }});
    none.hidden = !term || cards.some((card) => !card.hidden);
    channelGrid.hidden = !none.hidden;
  }};
  field.addEventListener('input', filter);
  // Going back to this page can bring the typed text back without an input event.
  window.addEventListener('pageshow', filter);
}}
const newChannel = document.getElementById('new-channel');
if (newChannel) {{
  const form = document.getElementById('new-channel-form');
  const show = (open) => {{
    form.hidden = !open;
    newChannel.setAttribute('aria-expanded', String(open));
    if (open) {{ window.scrollTo(0, 0); form.elements.title.focus(); }} else newChannel.focus();
  }};
  newChannel.addEventListener('click', () => show(form.hidden));
  form.addEventListener('keydown', (event) => {{ if (event.key === 'Escape') {{ event.stopPropagation(); show(false); }} }});
}}
</script>{ZOOM_SCRIPT}{SEARCH_SCRIPT}{MUSEUM_SCRIPT}{SELECTION_SCRIPT}{CHANNEL_SCRIPT}</body></html>"""


def db():
    connection = sqlite3.connect(DATABASE)
    connection.row_factory = sqlite3.Row
    for table, column in (("channels", "category TEXT NOT NULL DEFAULT ''"), ("channels", "favorite INTEGER NOT NULL DEFAULT 0"), ("blocks", "note TEXT NOT NULL DEFAULT ''")):
        try:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
        except sqlite3.OperationalError:
            pass
    connection.execute("CREATE TABLE IF NOT EXISTS categories (name TEXT PRIMARY KEY)")
    connection.execute("INSERT OR IGNORE INTO categories(name) SELECT category FROM channels WHERE category IS NOT NULL AND category != ''")
    connection.commit()
    return connection


def local_id(connection: sqlite3.Connection, table: str) -> int:
    value = connection.execute(f"SELECT COALESCE(MIN(id), 0) FROM {table}").fetchone()[0]
    return min(-1, int(value) - 1)


def cleanup_block(connection: sqlite3.Connection, block_id: int) -> None:
    if connection.execute("SELECT 1 FROM channel_blocks WHERE block_id = ? LIMIT 1", (block_id,)).fetchone():
        return
    asset = connection.execute("SELECT path FROM assets WHERE block_id = ?", (block_id,)).fetchone()
    if asset:
        relative = Path(asset["path"])
        if relative.parts and relative.parts[0] == "assets":
            relative = Path(*relative.parts[1:])
        (ASSETS / relative).unlink(missing_ok=True)
        for suffix in (".jpg", ".png", ".ql.png"):
            (THUMBS / (relative.name + suffix)).unlink(missing_ok=True)
        connection.execute("DELETE FROM assets WHERE block_id = ?", (block_id,))
    connection.execute("DELETE FROM blocks WHERE id = ?", (block_id,))


def timestamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def insert_channel(connection: sqlite3.Connection, title: str, category: str = "", description: str = "", visibility: str = "private") -> int:
    channel_id = local_id(connection, "channels")
    now = timestamp()
    connection.execute("INSERT INTO channels (id, slug, title, description, visibility, category, created_at, updated_at, raw_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (channel_id, f"local-{abs(channel_id)}", title, description, visibility, category, now, now, json.dumps({"local": True})))
    if category:
        connection.execute("INSERT OR IGNORE INTO categories(name) VALUES (?)", (category,))
    return channel_id


def require_channel(connection: sqlite3.Connection, channel_id: int) -> sqlite3.Row:
    channel = connection.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
    if not channel:
        raise ValueError("channel not found")
    return channel


def append_block(connection: sqlite3.Connection, channel_id: int, block_id: int, position: int | None = None) -> None:
    if position is None:
        position = connection.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM channel_blocks WHERE channel_id = ?", (channel_id,)).fetchone()[0]
    now = timestamp()
    connection.execute("INSERT OR IGNORE INTO channel_blocks VALUES (?, ?, ?, ?, ?)", (channel_id, block_id, position, now, json.dumps({"local": True, "connected_at": now})))


def insert_block(connection: sqlite3.Connection, channel_id: int, kind: str, title: str, content: str = "", source: str = "") -> int:
    require_channel(connection, channel_id)
    block_id = local_id(connection, "blocks")
    now = timestamp()
    connection.execute("INSERT INTO blocks (id, type, title, content, description, author_name, author_slug, source_url, created_at, updated_at, raw_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (block_id, kind, title, content, "", "Local archive", "local", source, now, now, json.dumps({"local": True, "created_at": now})))
    append_block(connection, channel_id, block_id)
    return block_id


def insert_file(connection: sqlite3.Connection, channel_id: int, data: bytes, content_type: str, filename: str, title: str, description: str = "", source: str = "") -> int:
    """Keeps a file in the archive and makes its block: an image, or an attachment."""
    block_id = local_id(connection, "blocks")
    digest = hashlib.sha1(data).hexdigest()[:12]
    stored = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
    if not Path(stored).suffix:
        stored += mimetypes.guess_extension(content_type) or ".bin"
    stored = f"local-{abs(block_id)}-{digest}-{stored}"
    folder = ASSETS / "channels" / str(channel_id)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / stored).write_bytes(data)
    now = timestamp()
    raw = json.dumps({"local": True, "filename": filename, "created_at": now})
    connection.execute("INSERT INTO blocks (id, type, title, content, description, author_name, author_slug, source_url, created_at, updated_at, raw_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (block_id, "image" if content_type.startswith("image/") else "attachment", title, "", description, "Local archive", "local", source, now, now, raw))
    connection.execute("INSERT INTO assets VALUES (?, ?, ?, ?, ?, ?)", (block_id, str(Path("assets") / "channels" / str(channel_id) / stored), "", content_type, len(data), "available"))
    append_block(connection, channel_id, block_id)
    return block_id


def saved_in(connection: sqlite3.Connection, page: str) -> str:
    """Links to the channels that already hold the museum work with this page."""
    rows = connection.execute("SELECT DISTINCT c.id, c.title, c.slug FROM blocks b JOIN channel_blocks cb ON cb.block_id = b.id JOIN channels c ON c.id = cb.channel_id WHERE b.source_url = ? ORDER BY lower(c.title)", (page,)).fetchall()
    links = "".join(f"<a href='/channel/{row['id']}'>{title_markup(row['title'] or row['slug'] or 'Untitled channel')}</a>" for row in rows)
    return f"<span>IN</span>{links}" if links else ""


def museum_card(work: museums.Work, saved: str) -> str:
    """A museum's artwork as a block. Its pictures come from the museum until it's saved."""
    title = work.title or "Untitled"
    # One artist links to all their works; a long list of names doesn't.
    artist = f"<a href='/search?q={quote(work.artist, safe='')}'>{esc(work.artist)}</a>" if work.artist and "," not in work.artist else esc(work.artist or ("Group exhibition" if work.key.startswith("cal:") else "Unknown artist"))
    details = " · ".join(part for part in (work.year, work.medium) if part)
    return (f"<article class='block museum-work' data-type='image' data-museum='{esc(work.key)}' data-source='{esc(work.page)}'><div class='block-visual'>"
            f"<img src='{esc(museums.picture_address(work.thumb))}' data-full='{esc(museums.picture_address(work.image))}' alt='{esc(title)}' loading='lazy' decoding='async' referrerpolicy='no-referrer'></div>"
            f"<div class='block-meta'><span>{esc(work.museum).upper()}</span><a href='{esc(work.page)}' target='_blank' rel='noreferrer'>SOURCE ↗</a></div>"
            f"<p class='museum-artist'>{artist}</p><h3>{esc(title)}</h3><p class='museum-details'>{esc(details)}</p><p class='block-channels museum-saved'>{saved}</p></article>")


def show_card(show: museums.Show) -> str:
    label = "CONTEMPORARY ART DAILY" if show.daily else "CONTEMPORARY ART LIBRARY"
    return (f"<a class='show-card' href='/exhibition/{esc(show.slug)}'><span class='show-picture'><img src='{esc(show.thumb)}' alt='' loading='lazy' decoding='async' referrerpolicy='no-referrer'></span>"
            f"<span class='show-label'>{label}</span><strong>{esc(show.artist or 'Group exhibition')}</strong><em>{esc(show.title)}</em><span>{esc(', '.join(part for part in (show.venue, show.year) if part))}</span></a>")


def block_from_text(text: str) -> tuple[str, str, str, str]:
    """(type, title, content, source) for pasted text: a lone URL becomes a link block."""
    text = text.strip()
    if re.fullmatch(r"(https?://|www\.)\S+", text):
        source = text if text.startswith("http") else "https://" + text
        parsed = urlparse(source)
        return "link", (parsed.netloc + parsed.path).removeprefix("www.").rstrip("/")[:300], "", source
    first_line = text.splitlines()[0].strip() if text else ""
    return "text", (first_line[:80] + ("…" if len(first_line) > 80 else "")) or "Untitled block", text, ""


def short_date(value: str | None) -> str:
    try:
        return time.strftime("%-d %b %Y", time.strptime((value or "")[:10], "%Y-%m-%d")).upper()
    except ValueError:
        return ""


def channel_block(connection: sqlite3.Connection, channel_id: int) -> int:
    """The 'channel' block that links to a channel page, made on first use."""
    existing = connection.execute("SELECT id FROM blocks WHERE type = 'channel' AND source_url = ?", (f"/channel/{channel_id}",)).fetchone()
    if existing:
        return existing["id"]
    channel = require_channel(connection, channel_id)
    block_id = local_id(connection, "blocks")
    now = timestamp()
    connection.execute("INSERT INTO blocks (id, type, title, content, description, author_name, author_slug, source_url, created_at, updated_at, raw_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (block_id, "channel", channel["title"] or channel["slug"], "", "", "Local archive", "local", f"/channel/{channel_id}", now, now, json.dumps({"local": True, "channel_id": channel_id})))
    return block_id


def linked_channel(connection: sqlite3.Connection, block_id: int) -> int | None:
    """The channel a 'channel' block points to, if it is one."""
    row = connection.execute("SELECT source_url FROM blocks WHERE id = ? AND type = 'channel'", (block_id,)).fetchone()
    match = re.fullmatch(r"/channel/(-?\d+)", row["source_url"] or "") if row else None
    return int(match.group(1)) if match else None


def set_channel_title(connection: sqlite3.Connection, channel_id: int, title: str) -> None:
    connection.execute("UPDATE channels SET title = ?, updated_at = ? WHERE id = ?", (title, timestamp(), channel_id))
    connection.execute("UPDATE blocks SET title = ? WHERE type = 'channel' AND source_url = ?", (title, f"/channel/{channel_id}"))


def set_block_title(connection: sqlite3.Connection, block_id: int, title: str) -> None:
    if not connection.execute("SELECT 1 FROM blocks WHERE id = ?", (block_id,)).fetchone():
        raise ValueError("block not found")
    # A nested channel's name is the channel's name, so renaming one renames both.
    channel_id = linked_channel(connection, block_id)
    if channel_id is not None and title and connection.execute("SELECT 1 FROM channels WHERE id = ?", (channel_id,)).fetchone():
        set_channel_title(connection, channel_id, title)
    connection.execute("UPDATE blocks SET title = ? WHERE id = ?", (title, block_id))


def delete_channel_rows(connection: sqlite3.Connection, channel_id: int) -> None:
    block_ids = [row[0] for row in connection.execute("SELECT block_id FROM channel_blocks WHERE channel_id = ?", (channel_id,)).fetchall()]
    nested = [row[0] for row in connection.execute("SELECT id FROM blocks WHERE type = 'channel' AND source_url = ?", (f"/channel/{channel_id}",)).fetchall()]
    connection.execute("DELETE FROM channel_blocks WHERE channel_id = ?", (channel_id,))
    connection.executemany("DELETE FROM channel_blocks WHERE block_id = ?", [(block_id,) for block_id in nested])
    connection.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
    for block_id in block_ids + nested:
        cleanup_block(connection, block_id)


def merge_channel_rows(connection: sqlite3.Connection, channel_ids: list[int], title: str, keep: bool) -> int:
    """Put every block of the channels into one new channel, in order, without duplicates."""
    sources = [require_channel(connection, channel_id) for channel_id in channel_ids]
    merged_id = insert_channel(connection, title, sources[0]["category"], next((row["description"] for row in sources if row["description"]), ""))
    if any(row["favorite"] for row in sources):
        connection.execute("UPDATE channels SET favorite = 1 WHERE id = ?", (merged_id,))
    position = 0
    for channel_id in channel_ids:
        for row in connection.execute("SELECT block_id FROM channel_blocks WHERE channel_id = ? ORDER BY position", (channel_id,)).fetchall():
            # A merged channel that contained another one would otherwise contain itself.
            if linked_channel(connection, row["block_id"]) in channel_ids:
                continue
            append_block(connection, merged_id, row["block_id"], position)
            position += 1
    if keep:
        return merged_id
    # Wherever an old channel was nested, nest the merged channel instead.
    placeholders = ",".join("?" * len(channel_ids))
    links = [row[0] for row in connection.execute(f"SELECT id FROM blocks WHERE type = 'channel' AND source_url IN ({placeholders})", [f"/channel/{channel_id}" for channel_id in channel_ids]).fetchall()]
    if links:
        link_marks = ",".join("?" * len(links))
        parents = connection.execute(f"SELECT channel_id, MIN(position) AS position FROM channel_blocks WHERE block_id IN ({link_marks}) AND channel_id NOT IN ({placeholders}) GROUP BY channel_id", links + channel_ids).fetchall()
        merged_link = channel_block(connection, merged_id)
        for parent in parents:
            append_block(connection, parent["channel_id"], merged_link, parent["position"])
    for channel_id in channel_ids:
        delete_channel_rows(connection, channel_id)
    return merged_id


def form_value(values: dict[str, list[str]], key: str) -> str:
    return values.get(key, [""])[0].strip()


def form_ids(values: dict[str, list[str]], key: str) -> list[int]:
    ids: list[int] = []
    for value in values.get(key, []):
        for part in value.split(","):
            if part.strip() and int(part) not in ids:
                ids.append(int(part))
    if not ids:
        raise ValueError("nothing selected")
    return ids


def batch_titles(title: str, count: int, numbered: bool) -> list[str]:
    """One name per item. Numbers replace '#' in the name, or are added at the end."""
    title = title.strip()[:300]
    if not title:
        raise ValueError("name cannot be empty")
    if not numbered or (count == 1 and "#" not in title):
        return [title] * count
    width = len(str(count))
    return [title.replace("#", str(index).zfill(width)) if "#" in title else f"{title} {str(index).zfill(width)}" for index in range(1, count + 1)]


def preview(source: Path) -> Path | None:
    """A Quick Look picture of a PDF, document or video, drawn once and kept."""
    target = THUMBS / (source.name + ".ql.png")
    if target.exists():
        return target
    THUMBS.mkdir(parents=True, exist_ok=True)
    scratch = THUMBS / f".ql-{threading.get_ident()}"
    scratch.mkdir(parents=True, exist_ok=True)
    subprocess.run(["qlmanage", "-t", "-s", str(THUMB_EDGE), "-o", str(scratch), str(source)], capture_output=True)
    drawn = next(iter(sorted(scratch.glob("*.png"))), None) if scratch.exists() else None
    if drawn:
        drawn.replace(target)
    if scratch.exists():
        for leftover in scratch.iterdir():
            leftover.unlink(missing_ok=True)
        scratch.rmdir()
    return target if target.exists() else None


def thumbnail(source: Path, content_type: str) -> Path:
    """Downscale a large image once with macOS `sips`; small images and GIFs are served as-is."""
    if content_type == "image/gif" or source.stat().st_size < THUMB_MIN_BYTES:
        return source
    png = content_type == "image/png"
    target = THUMBS / (source.name + (".png" if png else ".jpg"))
    if target.exists():
        return target
    THUMBS.mkdir(parents=True, exist_ok=True)
    scratch = target.with_name(f".{target.name}.{threading.get_ident()}")
    result = subprocess.run(["sips", "-Z", str(THUMB_EDGE), "-s", "format", "png" if png else "jpeg", str(source), "--out", str(scratch)], capture_output=True)
    if result.returncode or not scratch.exists():
        scratch.unlink(missing_ok=True)
        return source
    scratch.replace(target)
    return target


def select_button(kind: str) -> str:
    if READ_ONLY:
        return ""
    return f"<button class='select-button' type='button' data-select-toggle aria-pressed='false'>{'Select' if kind == 'channels' else 'SELECT BLOCKS'}</button>"


def selection_bar(kind: str) -> str:
    """Batch actions for the selected blocks or channels; the script fills in the count."""
    if READ_ONLY:
        return ""
    merge = "<button type='button' data-batch='merge' data-needs='2'>MERGE</button>" if kind == "channels" else ""
    return f"<div class='selection-bar' id='selection-bar' data-kind='{kind}' hidden><span class='selection-count' id='selection-count' aria-live='polite'>0 SELECTED</span><button type='button' data-batch='all'>SELECT ALL</button><button type='button' data-batch='rename' data-needs='1'>RENAME</button><button type='button' data-batch='move' data-needs='1'>MOVE TO…</button>{merge}<button type='button' class='danger' data-batch='delete' data-needs='1'>DELETE</button><button type='button' data-batch='done'>DONE</button></div><dialog class='batch-dialog' id='batch-dialog'><form id='batch-form' method='dialog'></form></dialog>"


def block_card(row: sqlite3.Row, extra: str = "") -> str:
    asset = row["asset_path"]
    kind = esc(row["type"]).upper()
    source_value = esc(row["source_url"])
    if asset and row["type"] == "image":
        thumb = "/thumbs/" + asset.removeprefix("assets/")
        visual = f"<img src='{esc(thumb)}' data-full='/{esc(asset)}' alt='{esc(row['title'] or row['author_name'] or kind)}' loading='lazy' decoding='async'>"
    elif asset and row["type"] in ("link", "embed"):
        # The page's picture from Are.na; the block's SOURCE link stays in the meta line.
        thumb = "/thumbs/" + asset.removeprefix("assets/")
        visual = f"<img src='{esc(thumb)}' data-full='/{esc(asset)}' alt='{esc(row['title'] or row['source_url'] or kind)}' loading='lazy' decoding='async'>"
    elif asset:
        # A div, not a link: attachments open the modal like every other block, and
        # the modal carries the download.
        preview_src = "/thumbs/" + asset.removeprefix("assets/")
        picture = f"<img class='block-preview' src='{esc(preview_src)}' alt='' loading='lazy' decoding='async' onerror='this.remove()'>"
        visual = f"<div class='download-block'>{picture}{kind}<br><strong>{esc(row['title'] or 'Attached file')}</strong></div>"
    elif row["type"] == "channel":
        visual = f"<a class='channel-block' href='{esc(row['source_url'])}'><span>CHANNEL</span><strong>{title_markup(row['title'] or 'Untitled channel')}</strong></a>"
    elif row["type"] == "text":
        visual = f"<div class='text-block'>{esc(row['content'])}</div>"
    else:
        visual = f"<div class='empty-block'><span>{kind}</span><strong>{title_markup(row['title'] or row['source_url'] or 'Untitled block')}</strong></div>"
    source = f"<a href='{esc(row['source_url'])}' target='_blank' rel='noreferrer'>SOURCE ↗</a>" if row["source_url"] and row["type"] != "channel" else ""
    download = f" data-download='/{esc(asset)}'" if asset and row["type"] not in ("image", "link", "embed") else ""
    source_attribute = f" data-source='{source_value}'" if source_value else ""
    note = row["note"] if "note" in row.keys() else ""
    note_markup = f"<p class='block-note'{'' if note else ' hidden'}>{esc(note)}</p>"
    remove = ""
    draggable = ""
    if "parent_channel_id" in row.keys() and not READ_ONLY:
        remove = f"<form class='block-remove' method='post' action='/remove-block'><input type='hidden' name='channel_id' value='{row['parent_channel_id']}'><input type='hidden' name='block_id' value='{row['id']}'><button type='submit'>REMOVE</button></form>"
        draggable = f" draggable='true' data-draggable-block data-select-id='{row['id']}'"
    return f"<article class='block' data-type='{esc(row['type'])}' data-block-id='{row['id']}'{source_attribute}{download}{draggable}><div class='block-visual'>{visual}{remove}</div><div class='block-meta'><span>{kind}</span><span>{esc(row['author_name'])}</span>{source}</div><h3>{title_markup(row['title'])}</h3>{note_markup}{extra}</article>"


def abc_grid(blocks: list[sqlite3.Row]) -> str:
    """Blocks sorted by name under a heading for each first letter; untitled ones go last."""
    def name(row: sqlite3.Row) -> str:
        return (row["title"] or "").strip()

    # Numbers compare as numbers, so "img 2" comes before "img 10".
    def key(row: sqlite3.Row) -> list[object]:
        return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name(row).casefold())]

    rows = sorted((row for row in blocks if name(row)), key=key) + [row for row in blocks if not name(row)]
    parts: list[str] = []
    heading = None
    for row in rows:
        title = name(row)
        letter = (title[0].upper() if title[0].isalpha() else "#") if title else "UNTITLED"
        if letter != heading:
            heading = letter
            parts.append(f"<h2 class='letter-heading'>{esc(letter)}</h2>")
        parts.append(block_card(row))
    return "".join(parts)


class Handler(BaseHTTPRequestHandler):
    def send_html(self, content: str, status: int = 200) -> None:
        data = content.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if path == "/style.css":
            data = (ROOT / "style.css").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/css; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if path.startswith(("/assets/", "/thumbs/")):
            relative = Path(path.split("/", 2)[2])
            if ".." in relative.parts:
                self.send_error(400)
                return
            target = ASSETS / relative
            if target.exists() and target.is_file():
                connection = db()
                asset = connection.execute("SELECT content_type FROM assets WHERE path = ?", (str(Path("assets") / relative),)).fetchone()
                connection.close()
                content_type = asset["content_type"] if asset else "application/octet-stream"
                if path.startswith("/thumbs/"):
                    if content_type.startswith("image/"):
                        target = thumbnail(target, content_type)
                    else:
                        drawn = preview(target)
                        if drawn is None:
                            self.send_error(404)
                            return
                        target = drawn
                    if target.parent == THUMBS:
                        content_type = "image/png" if target.suffix == ".png" else "image/jpeg"
                data = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                # Asset names carry a content hash, so the browser can keep them indefinitely.
                self.send_header("Cache-Control", "public, max-age=31536000, immutable")
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_error(404)
            return
        try:
            if path == "/":
                self.index(parsed.query)
            elif path == "/view":
                self.view(parsed.query)
            elif path == "/search":
                self.search(parsed.query)
            elif path.startswith("/channel/"):
                self.channel(int(path.rsplit("/", 1)[1]))
            elif path.startswith("/museum-picture/"):
                self.museum_picture(path.split("/", 2)[2])
            elif path == "/show-search":
                self.show_search(parsed.query)
            elif path.startswith("/exhibition/"):
                self.exhibition(path.split("/", 2)[2])
            elif path == "/museum-search":
                self.museum_search(parsed.query)
            elif path == "/update" and not ONLINE:
                self.send_html(layout("Update", UPDATE_PAGE))
            elif path == "/api/channels":
                self.channels_json()
            else:
                self.send_error(404)
        except (sqlite3.Error, ValueError) as error:
            self.send_html(layout("Archive error", f"<section class='notice'><h1>Archive unavailable</h1><p>{esc(error)}</p><p>Run the importer first.</p></section>"), 500)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        if READ_ONLY:
            self.send_html(layout("Read-only", "<section class='notice'><h1>Archive is read-only</h1><p>It is open on another Mac. Quit it there, then reopen the app here to edit.</p></section>"), 403)
            return
        if self.path in ("/upload-image", "/upload-file"):
            try:
                self.upload_file(body, images_only=self.path == "/upload-image")
            except (sqlite3.Error, ValueError, OSError) as error:
                self.send_html(layout("Archive error", f"<section class='notice'><h1>Could not upload image</h1><p>{esc(error)}</p></section>"), 400)
            return
        # Blank values are kept, so a field can be cleared (an empty category or description).
        values = parse_qs(body.decode("utf-8"), keep_blank_values=True)
        try:
            if self.path == "/create-channel":
                self.create_channel(values)
            elif self.path == "/set-channel":
                self.set_channel(values)
            elif self.path == "/create-block":
                self.create_block(values)
            elif self.path == "/add-block":
                self.add_block(values)
            elif self.path == "/save-artwork":
                self.save_artwork(values)
            elif self.path == "/remove-block":
                self.remove_block(values)
            elif self.path == "/connect-block":
                self.connect_block(values)
            elif self.path == "/connect-channel":
                self.connect_channel(values)
            elif self.path == "/delete-channel":
                self.delete_channel(values)
            elif self.path == "/set-title":
                self.set_title(values)
            elif self.path == "/set-source":
                self.set_source(values)
            elif self.path == "/set-note":
                self.set_note(values)
            elif self.path == "/toggle-favorite":
                self.toggle_favorite(values)
            elif self.path == "/rename-blocks":
                self.rename_blocks(values)
            elif self.path == "/move-blocks":
                self.move_blocks(values)
            elif self.path == "/delete-blocks":
                self.delete_blocks(values)
            elif self.path == "/rename-channels":
                self.rename_channels(values)
            elif self.path == "/move-channels":
                self.move_channels(values)
            elif self.path == "/merge-channels":
                self.merge_channels(values)
            elif self.path == "/delete-channels":
                self.delete_channels(values)
            else:
                self.send_error(404)
        except (sqlite3.Error, ValueError, OSError) as error:
            self.send_html(layout("Archive error", f"<section class='notice'><h1>Could not update archive</h1><p>{esc(error)}</p></section>"), 400)

    def cookie(self, name: str) -> str:
        for part in self.headers.get("Cookie", "").split(";"):
            key, _, value = part.strip().partition("=")
            if key == name:
                return unquote(value)
        return ""

    def redirect(self, location: str) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        self.end_headers()

    def send_json(self, value: object) -> None:
        data = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def create_channel(self, values: dict[str, list[str]]) -> None:
        title = form_value(values, "title") or "Untitled channel"
        description = form_value(values, "description")
        visibility = form_value(values, "visibility") or "private"
        if visibility not in {"public", "closed", "private"}:
            visibility = "private"
        connection = db()
        channel_id = insert_channel(connection, title, form_value(values, "category"), description, visibility)
        connection.commit()
        connection.close()
        self.redirect(f"/channel/{channel_id}")

    def set_channel(self, values: dict[str, list[str]]) -> None:
        """Save whichever of a channel's title, description and category were sent."""
        channel_id = int(form_value(values, "channel_id"))
        connection = db()
        require_channel(connection, channel_id)
        if "title" in values:
            title = form_value(values, "title")[:300]
            if not title:
                raise ValueError("channel name cannot be empty")
            set_channel_title(connection, channel_id, title)
        if "description" in values:
            connection.execute("UPDATE channels SET description = ? WHERE id = ?", (values["description"][0].strip()[:2000], channel_id))
        if "category" in values:
            category = form_value(values, "category")[:100]
            connection.execute("UPDATE channels SET category = ? WHERE id = ?", (category, channel_id))
            if category:
                connection.execute("INSERT OR IGNORE INTO categories(name) VALUES (?)", (category,))
        connection.execute("UPDATE channels SET updated_at = ? WHERE id = ?", (timestamp(), channel_id))
        channel = require_channel(connection, channel_id)
        connection.commit()
        connection.close()
        self.send_json({"title": channel["title"], "description": channel["description"] or "", "category": channel["category"] or ""})

    def create_block(self, values: dict[str, list[str]]) -> None:
        channel_id = int(form_value(values, "channel_id"))
        kind = form_value(values, "type") or "text"
        if kind not in {"text", "link"}:
            kind = "text"
        connection = db()
        insert_block(connection, channel_id, kind, form_value(values, "title") or "Untitled block", form_value(values, "content"), form_value(values, "source_url") if kind == "link" else "")
        connection.commit()
        connection.close()
        self.redirect(f"/channel/{channel_id}")

    def add_block(self, values: dict[str, list[str]]) -> None:
        """A block from typed or pasted text: a lone link becomes a link block, anything else text."""
        channel_id = int(form_value(values, "channel_id"))
        text = values.get("text", [""])[0].strip()
        if not text:
            raise ValueError("nothing to add")
        connection = db()
        block_id = insert_block(connection, channel_id, *block_from_text(text[:20000]))
        connection.commit()
        connection.close()
        self.send_json({"block_id": block_id})

    def remove_block(self, values: dict[str, list[str]]) -> None:
        channel_id = int(form_value(values, "channel_id"))
        block_id = int(form_value(values, "block_id"))
        connection = db()
        connection.execute("DELETE FROM channel_blocks WHERE channel_id = ? AND block_id = ?", (channel_id, block_id))
        cleanup_block(connection, block_id)
        connection.commit()
        connection.close()
        self.redirect(f"/channel/{channel_id}")

    def set_title(self, values: dict[str, list[str]]) -> None:
        block_id = int(form_value(values, "block_id"))
        title = form_value(values, "title")[:300]
        connection = db()
        set_block_title(connection, block_id, title)
        connection.commit()
        connection.close()
        self.send_response(204)
        self.end_headers()

    def set_source(self, values: dict[str, list[str]]) -> None:
        block_id = int(form_value(values, "block_id"))
        link = form_value(values, "source_url")[:2000]
        if link and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", link):
            link = "https://" + link
        connection = db()
        if not connection.execute("SELECT 1 FROM blocks WHERE id = ?", (block_id,)).fetchone():
            raise ValueError("block not found")
        connection.execute("UPDATE blocks SET source_url = ? WHERE id = ?", (link, block_id))
        connection.commit()
        connection.close()
        self.send_json({"source_url": link})

    def set_note(self, values: dict[str, list[str]]) -> None:
        block_id = int(form_value(values, "block_id"))
        note = values.get("note", [""])[0].strip()[:2000]
        connection = db()
        if not connection.execute("SELECT 1 FROM blocks WHERE id = ?", (block_id,)).fetchone():
            raise ValueError("block not found")
        connection.execute("UPDATE blocks SET note = ? WHERE id = ?", (note, block_id))
        connection.commit()
        connection.close()
        self.send_response(204)
        self.end_headers()

    def connect_block(self, values: dict[str, list[str]]) -> None:
        channel_id = int(form_value(values, "channel_id"))
        block_id = int(form_value(values, "block_id"))
        connection = db()
        require_channel(connection, channel_id)
        if not connection.execute("SELECT 1 FROM blocks WHERE id = ?", (block_id,)).fetchone():
            raise ValueError("block not found")
        append_block(connection, channel_id, block_id)
        connection.commit()
        connection.close()
        self.send_response(204)
        self.end_headers()

    def connect_channel(self, values: dict[str, list[str]]) -> None:
        source_id = int(form_value(values, "source_id"))
        channel_id = int(form_value(values, "channel_id"))
        if source_id == channel_id:
            raise ValueError("a channel cannot contain itself")
        connection = db()
        require_channel(connection, channel_id)
        # Nested channels are 'channel' blocks that link to the channel page.
        append_block(connection, channel_id, channel_block(connection, source_id))
        connection.commit()
        connection.close()
        self.send_response(204)
        self.end_headers()

    def rename_blocks(self, values: dict[str, list[str]]) -> None:
        block_ids = form_ids(values, "block_ids")
        titles = batch_titles(form_value(values, "title"), len(block_ids), form_value(values, "numbered") == "1")
        connection = db()
        for block_id, title in zip(block_ids, titles):
            set_block_title(connection, block_id, title)
        connection.commit()
        connection.close()
        self.send_json({"titles": titles})

    def move_blocks(self, values: dict[str, list[str]]) -> None:
        """Move blocks to another channel, or to a new one that can sit inside this channel."""
        channel_id = int(form_value(values, "channel_id"))
        block_ids = form_ids(values, "block_ids")
        keep = form_value(values, "keep") == "1"
        new_title = form_value(values, "new_title")
        connection = db()
        channel = require_channel(connection, channel_id)
        if new_title:
            target_id = insert_channel(connection, new_title, channel["category"])
        else:
            target_id = int(form_value(values, "target_id"))
            require_channel(connection, target_id)
            if target_id == channel_id:
                raise ValueError("the blocks are already in this channel")
        marks = ",".join("?" * len(block_ids))
        rows = connection.execute(f"SELECT block_id, position FROM channel_blocks WHERE channel_id = ? AND block_id IN ({marks})", [channel_id] + block_ids).fetchall()
        positions = {row["block_id"]: row["position"] for row in rows}
        # A channel can't be moved into itself.
        moved = [block_id for block_id in block_ids if block_id in positions and linked_channel(connection, block_id) != target_id]
        for block_id in moved:
            append_block(connection, target_id, block_id)
        if not keep:
            connection.executemany("DELETE FROM channel_blocks WHERE channel_id = ? AND block_id = ?", [(channel_id, block_id) for block_id in moved])
        if new_title and form_value(values, "nest") == "1":
            # The new channel takes the place of the first block that went into it.
            first = min((positions[block_id] for block_id in moved), default=None) if not keep else None
            append_block(connection, channel_id, channel_block(connection, target_id), first)
        connection.execute("UPDATE channels SET updated_at = ? WHERE id IN (?, ?)", (timestamp(), channel_id, target_id))
        connection.commit()
        connection.close()
        self.send_json({"channel_id": target_id, "moved": len(moved)})

    def delete_blocks(self, values: dict[str, list[str]]) -> None:
        """Take blocks out of a channel. A block no other channel holds is deleted with its file."""
        channel_id = int(form_value(values, "channel_id"))
        block_ids = form_ids(values, "block_ids")
        connection = db()
        for block_id in block_ids:
            connection.execute("DELETE FROM channel_blocks WHERE channel_id = ? AND block_id = ?", (channel_id, block_id))
            cleanup_block(connection, block_id)
        connection.commit()
        connection.close()
        self.send_json({"deleted": len(block_ids)})

    def rename_channels(self, values: dict[str, list[str]]) -> None:
        channel_ids = form_ids(values, "channel_ids")
        titles = batch_titles(form_value(values, "title"), len(channel_ids), form_value(values, "numbered") == "1")
        connection = db()
        for channel_id, title in zip(channel_ids, titles):
            require_channel(connection, channel_id)
            set_channel_title(connection, channel_id, title)
        connection.commit()
        connection.close()
        self.send_json({"titles": titles})

    def move_channels(self, values: dict[str, list[str]]) -> None:
        """Nest channels inside another channel, or inside a new one."""
        channel_ids = form_ids(values, "channel_ids")
        new_title = form_value(values, "new_title")
        connection = db()
        for channel_id in channel_ids:
            require_channel(connection, channel_id)
        if new_title:
            target_id = insert_channel(connection, new_title)
        else:
            target_id = int(form_value(values, "target_id"))
            require_channel(connection, target_id)
        for channel_id in channel_ids:
            if channel_id != target_id:
                append_block(connection, target_id, channel_block(connection, channel_id))
        connection.execute("UPDATE channels SET updated_at = ? WHERE id = ?", (timestamp(), target_id))
        connection.commit()
        connection.close()
        self.send_json({"channel_id": target_id})

    def merge_channels(self, values: dict[str, list[str]]) -> None:
        channel_ids = form_ids(values, "channel_ids")
        if len(channel_ids) < 2:
            raise ValueError("choose at least two channels to merge")
        title = form_value(values, "title")
        if not title:
            raise ValueError("channel name cannot be empty")
        connection = db()
        merged_id = merge_channel_rows(connection, channel_ids, title, form_value(values, "keep") == "1")
        connection.commit()
        connection.close()
        self.send_json({"channel_id": merged_id})

    def delete_channels(self, values: dict[str, list[str]]) -> None:
        channel_ids = form_ids(values, "channel_ids")
        connection = db()
        for channel_id in channel_ids:
            delete_channel_rows(connection, channel_id)
        connection.commit()
        connection.close()
        self.send_json({"deleted": len(channel_ids)})

    def upload_file(self, body: bytes, images_only: bool) -> None:
        content_type = self.headers.get("Content-Type", "")
        if not content_type.startswith("multipart/form-data"):
            raise ValueError("image upload must use multipart form data")
        message = BytesParser(policy=email_policy).parsebytes(f"Content-Type: {content_type}\r\n\r\n".encode() + body)
        fields = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
        channel_id = int((fields["channel_id"].get_content() if "channel_id" in fields else "0").strip() or "0")
        image = fields.get("image") or fields.get("file")
        if image is None or image.get_filename() is None:
            raise ValueError("file missing")
        upload_name = image.get_filename()
        image_type = image.get_content_type() if image.get_content_type() != "application/octet-stream" else mimetypes.guess_type(upload_name)[0] or "application/octet-stream"
        is_image = image_type.startswith("image/")
        if images_only and not is_image:
            raise ValueError("only image files are supported")
        source = fields["source_url"].get_content().strip() if "source_url" in fields else ""
        connection = db()
        if not connection.execute("SELECT 1 FROM channels WHERE id = ?", (channel_id,)).fetchone():
            raise ValueError("channel not found")
        data = image.get_payload(decode=True) or b""
        if not data:
            raise ValueError("image file is empty")
        name = Path(upload_name or "Untitled image").name
        insert_file(connection, channel_id, data, image_type, name, name, source=source)
        connection.commit()
        connection.close()
        self.send_response(204)
        self.end_headers()

    def set_source(self, values: dict[str, list[str]]) -> None:
        block_id = int(form_value(values, "block_id"))
        link = form_value(values, "source_url")[:2000]
        if link and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", link):
            link = "https://" + link
        connection = db()
        if not connection.execute("SELECT 1 FROM blocks WHERE id = ?", (block_id,)).fetchone():
            raise ValueError("block not found")
        connection.execute("UPDATE blocks SET source_url = ? WHERE id = ?", (link, block_id))
        connection.commit()
        connection.close()
        self.send_json({"source_url": link})

    def set_note(self, values: dict[str, list[str]]) -> None:
        block_id = int(form_value(values, "block_id"))
        note = values.get("note", [""])[0].strip()[:2000]
        connection = db()
        if not connection.execute("SELECT 1 FROM blocks WHERE id = ?", (block_id,)).fetchone():
            raise ValueError("block not found")
        connection.execute("UPDATE blocks SET note = ? WHERE id = ?", (note, block_id))
        connection.commit()
        connection.close()
        self.send_response(204)
        self.end_headers()

    def connect_block(self, values: dict[str, list[str]]) -> None:
        channel_id = int(form_value(values, "channel_id"))
        block_id = int(form_value(values, "block_id"))
        connection = db()
        require_channel(connection, channel_id)
        if not connection.execute("SELECT 1 FROM blocks WHERE id = ?", (block_id,)).fetchone():
            raise ValueError("block not found")
        append_block(connection, channel_id, block_id)
        connection.commit()
        connection.close()
        self.send_response(204)
        self.end_headers()

    def connect_channel(self, values: dict[str, list[str]]) -> None:
        source_id = int(form_value(values, "source_id"))
        channel_id = int(form_value(values, "channel_id"))
        if source_id == channel_id:
            raise ValueError("a channel cannot contain itself")
        connection = db()
        require_channel(connection, channel_id)
        # Nested channels are 'channel' blocks that link to the channel page.
        append_block(connection, channel_id, channel_block(connection, source_id))
        connection.commit()
        connection.close()
        self.send_response(204)
        self.end_headers()

    def rename_blocks(self, values: dict[str, list[str]]) -> None:
        block_ids = form_ids(values, "block_ids")
        titles = batch_titles(form_value(values, "title"), len(block_ids), form_value(values, "numbered") == "1")
        connection = db()
        for block_id, title in zip(block_ids, titles):
            set_block_title(connection, block_id, title)
        connection.commit()
        connection.close()
        self.send_json({"titles": titles})

    def move_blocks(self, values: dict[str, list[str]]) -> None:
        """Move blocks to another channel, or to a new one that can sit inside this channel."""
        channel_id = int(form_value(values, "channel_id"))
        block_ids = form_ids(values, "block_ids")
        keep = form_value(values, "keep") == "1"
        new_title = form_value(values, "new_title")
        connection = db()
        channel = require_channel(connection, channel_id)
        if new_title:
            target_id = insert_channel(connection, new_title, channel["category"])
        else:
            target_id = int(form_value(values, "target_id"))
            require_channel(connection, target_id)
            if target_id == channel_id:
                raise ValueError("the blocks are already in this channel")
        marks = ",".join("?" * len(block_ids))
        rows = connection.execute(f"SELECT block_id, position FROM channel_blocks WHERE channel_id = ? AND block_id IN ({marks})", [channel_id] + block_ids).fetchall()
        positions = {row["block_id"]: row["position"] for row in rows}
        # A channel can't be moved into itself.
        moved = [block_id for block_id in block_ids if block_id in positions and linked_channel(connection, block_id) != target_id]
        for block_id in moved:
            append_block(connection, target_id, block_id)
        if not keep:
            connection.executemany("DELETE FROM channel_blocks WHERE channel_id = ? AND block_id = ?", [(channel_id, block_id) for block_id in moved])
        if new_title and form_value(values, "nest") == "1":
            # The new channel takes the place of the first block that went into it.
            first = min((positions[block_id] for block_id in moved), default=None) if not keep else None
            append_block(connection, channel_id, channel_block(connection, target_id), first)
        connection.execute("UPDATE channels SET updated_at = ? WHERE id IN (?, ?)", (timestamp(), channel_id, target_id))
        connection.commit()
        connection.close()
        self.send_json({"channel_id": target_id, "moved": len(moved)})

    def delete_blocks(self, values: dict[str, list[str]]) -> None:
        """Take blocks out of a channel. A block no other channel holds is deleted with its file."""
        channel_id = int(form_value(values, "channel_id"))
        block_ids = form_ids(values, "block_ids")
        connection = db()
        for block_id in block_ids:
            connection.execute("DELETE FROM channel_blocks WHERE channel_id = ? AND block_id = ?", (channel_id, block_id))
            cleanup_block(connection, block_id)
        connection.commit()
        connection.close()
        self.send_json({"deleted": len(block_ids)})

    def rename_channels(self, values: dict[str, list[str]]) -> None:
        channel_ids = form_ids(values, "channel_ids")
        titles = batch_titles(form_value(values, "title"), len(channel_ids), form_value(values, "numbered") == "1")
        connection = db()
        for channel_id, title in zip(channel_ids, titles):
            require_channel(connection, channel_id)
            set_channel_title(connection, channel_id, title)
        connection.commit()
        connection.close()
        self.send_json({"titles": titles})

    def move_channels(self, values: dict[str, list[str]]) -> None:
        """Nest channels inside another channel, or inside a new one."""
        channel_ids = form_ids(values, "channel_ids")
        new_title = form_value(values, "new_title")
        connection = db()
        for channel_id in channel_ids:
            require_channel(connection, channel_id)
        if new_title:
            target_id = insert_channel(connection, new_title)
        else:
            target_id = int(form_value(values, "target_id"))
            require_channel(connection, target_id)
        for channel_id in channel_ids:
            if channel_id != target_id:
                append_block(connection, target_id, channel_block(connection, channel_id))
        connection.execute("UPDATE channels SET updated_at = ? WHERE id = ?", (timestamp(), target_id))
        connection.commit()
        connection.close()
        self.send_json({"channel_id": target_id})

    def merge_channels(self, values: dict[str, list[str]]) -> None:
        channel_ids = form_ids(values, "channel_ids")
        if len(channel_ids) < 2:
            raise ValueError("choose at least two channels to merge")
        title = form_value(values, "title")
        if not title:
            raise ValueError("channel name cannot be empty")
        connection = db()
        merged_id = merge_channel_rows(connection, channel_ids, title, form_value(values, "keep") == "1")
        connection.commit()
        connection.close()
        self.send_json({"channel_id": merged_id})

    def delete_channels(self, values: dict[str, list[str]]) -> None:
        channel_ids = form_ids(values, "channel_ids")
        connection = db()
        for channel_id in channel_ids:
            delete_channel_rows(connection, channel_id)
        connection.commit()
        connection.close()
        self.send_json({"deleted": len(channel_ids)})

    def upload_file(self, body: bytes, images_only: bool) -> None:
        content_type = self.headers.get("Content-Type", "")
        if not content_type.startswith("multipart/form-data"):
            raise ValueError("image upload must use multipart form data")
        message = BytesParser(policy=email_policy).parsebytes(f"Content-Type: {content_type}\r\n\r\n".encode() + body)
        fields = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
        channel_id = int((fields["channel_id"].get_content() if "channel_id" in fields else "0").strip() or "0")
        image = fields.get("image") or fields.get("file")
        if image is None or image.get_filename() is None:
            raise ValueError("file missing")
        upload_name = image.get_filename()
        image_type = image.get_content_type() if image.get_content_type() != "application/octet-stream" else mimetypes.guess_type(upload_name)[0] or "application/octet-stream"
        is_image = image_type.startswith("image/")
        if images_only and not is_image:
            raise ValueError("only image files are supported")
        source = fields["source_url"].get_content().strip() if "source_url" in fields else ""
        connection = db()
        if not connection.execute("SELECT 1 FROM channels WHERE id = ?", (channel_id,)).fetchone():
            raise ValueError("channel not found")
        data = image.get_payload(decode=True) or b""
        if not data:
            raise ValueError("image file is empty")
        block_id = local_id(connection, "blocks")
        digest = hashlib.sha1(data).hexdigest()[:12]
        suffix = Path(upload_name or "image").suffix.lower() or mimetypes.guess_extension(image_type) or ".bin"
        original_name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(upload_name or "image").name)
        if not Path(original_name).suffix:
            original_name += suffix
        filename = f"local-{abs(block_id)}-{digest}-{original_name}"
        channel_assets = ASSETS / "channels" / str(channel_id)
        channel_assets.mkdir(parents=True, exist_ok=True)
        (channel_assets / filename).write_bytes(data)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        title = Path(upload_name or "Untitled image").name
        raw = json.dumps({"local": True, "filename": title, "created_at": now})
        position = connection.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM channel_blocks WHERE channel_id = ?", (channel_id,)).fetchone()[0]
        connection.execute("INSERT INTO blocks (id, type, title, content, description, author_name, author_slug, source_url, created_at, updated_at, raw_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (block_id, "image" if is_image else "attachment", title, "", "", "Local archive", "local", source, now, now, raw))
        connection.execute("INSERT INTO assets VALUES (?, ?, ?, ?, ?, ?)", (block_id, str(Path("assets") / "channels" / str(channel_id) / filename), "", image_type, len(data), "available"))
        connection.execute("INSERT INTO channel_blocks VALUES (?, ?, ?, ?, ?)", (channel_id, block_id, position, now, raw))
        connection.commit()
        connection.close()
        self.send_response(204)
        self.end_headers()

    def channels_json(self) -> None:
        connection = db()
        rows = connection.execute("SELECT c.id, c.title, c.slug, c.category, c.favorite, c.updated_at, COUNT(cb.block_id) AS block_count FROM channels c LEFT JOIN channel_blocks cb ON cb.channel_id = c.id GROUP BY c.id ORDER BY lower(c.title)").fetchall()
        connection.close()
        channels = [{"id": row["id"], "title": row["title"] or row["slug"] or "Untitled channel", "category": row["category"] or "", "favorite": bool(row["favorite"]), "updated_at": row["updated_at"] or "", "block_count": row["block_count"]} for row in rows]
        self.send_json({"channels": channels, "read_only": READ_ONLY})

    def toggle_favorite(self, values: dict[str, list[str]]) -> None:
        channel_id = int(form_value(values, "channel_id"))
        connection = db()
        connection.execute("UPDATE channels SET favorite = 1 - favorite WHERE id = ?", (channel_id,))
        connection.commit()
        connection.close()
        next_url = form_value(values, "next")
        self.redirect(next_url if next_url.startswith("/") and not next_url.startswith("//") else f"/channel/{channel_id}")

    def delete_channel(self, values: dict[str, list[str]]) -> None:
        channel_id = int(form_value(values, "channel_id"))
        connection = db()
        delete_channel_rows(connection, channel_id)
        connection.commit()
        connection.close()
        self.redirect("/")

    def index(self, query_string: str = "") -> None:
        params = parse_qs(query_string)
        sort = params.get("sort", ["abc"])[0]
        category = params.get("category", [""])[0]
        favorites_only = params.get("favorites", [""])[0] == "1"
        direction = "DESC" if params.get("direction", ["asc"])[0].lower() == "desc" else "ASC"
        order = {"newest": f"COALESCE(c.updated_at, '') {direction}, lower(c.title) ASC", "category": f"lower(c.category) {direction}, lower(c.title) ASC", "abc": f"lower(c.title) {direction}"}.get(sort, "lower(c.title) ASC")
        connection = db()
        conditions = (["c.category = ?"] if category else []) + (["c.favorite = 1"] if favorites_only else [])
        where = "WHERE " + " AND ".join(conditions) if conditions else ""
        values = (category,) if category else ()
        channels = connection.execute(f"SELECT c.*, COUNT(cb.block_id) AS block_count FROM channels c LEFT JOIN channel_blocks cb ON cb.channel_id = c.id {where} GROUP BY c.id ORDER BY {order}", values).fetchall()
        categories = connection.execute("SELECT name FROM categories ORDER BY lower(name)").fetchall()
        favorites = connection.execute("SELECT id, title, slug FROM channels WHERE favorite = 1 ORDER BY lower(title)").fetchall()
        connection.close()
        def drag(channel_id: int) -> str:
            return "" if READ_ONLY else f" data-drop-channel='{channel_id}' draggable='true' data-draggable-channel='{channel_id}' data-select-id='{channel_id}'"

        cards = "".join(f"<a class='channel-card' href='/channel/{row['id']}' {drag(row['id'])}><span class='eyebrow category-chip' data-category-link data-category-url='/?sort=category&direction=asc&category={quote(row['category'] or '')}'>{'★ ' if row['favorite'] else ''}{esc(row['category'] or 'UNCATEGORIZED').upper()} · {row['block_count']} BLOCKS</span><h2>{title_markup(row['title'] or row['slug'])}</h2><p>{esc(row['description'])}</p></a>" for row in channels)
        empty = '<div class="notice">No favorite channels yet. Star a channel in the Mac app to show it here.</div>' if ONLINE else '<div class="notice">No channels imported yet.</div>'
        newest = sort == "newest"
        descending = direction == "DESC"

        def address(**changes: str) -> str:
            """This view with the given parts changed, so a tab keeps the sorting and the other way round."""
            parts = {"sort": "newest" if newest else "abc", "direction": direction.lower(), "category": category, "favorites": "1" if favorites_only else ""} | changes
            return "/?" + esc(urlencode({key: value for key, value in parts.items() if value}))

        def tab(label: str, active: bool, **changes: str) -> str:
            current = " class='active' aria-current='page'" if active else ""
            return f"<a{current} href='{address(**changes)}'>{esc(label)}</a>"

        # Online every channel is a favorite, so there is no Favorites tab or row.
        tabs = tab("All", not category and not favorites_only, category="", favorites="")
        tabs += "" if ONLINE else tab("Favorites", favorites_only, category="", favorites="1")
        tabs += "".join(tab(row["name"], row["name"] == category, category=row["name"], favorites="") for row in categories)
        # One link that steps through the three orders.
        label, following = ("Newest", ("abc", "asc")) if newest else ("Z–A", ("newest", "desc")) if descending else ("A–Z", ("abc", "desc"))
        sorting = f"<a class='sort-link' href='{address(sort=following[0], direction=following[1])}' title='Change the order'>Sort: {label}</a>"
        view = f"<section class='main-menu'><nav class='menu-tabs' aria-label='Channels'>{tabs}</nav><div class='menu-tools'>{sorting}{select_button('channels')}</div></section>"
        if favorites and not ONLINE:
            view += "<nav class='favorite-links' aria-label='Favorite channels'>" + "".join(f"<a href='/channel/{row['id']}'>{title_markup(row['title'] or row['slug'])}</a>" for row in favorites) + "</nav>"
        action = create = ""
        if not READ_ONLY:
            action = "<button class='new-channel' id='new-channel' type='button' aria-expanded='false' aria-controls='new-channel-form'>+ New<span> channel</span></button>"
            options = "".join(f"<option value='{esc(row['name'])}'></option>" for row in categories)
            create = f"<form method='post' action='/create-channel' class='new-channel-form' id='new-channel-form' hidden><input name='title' placeholder='Channel name' aria-label='Channel name' autocomplete='off' required><input name='description' placeholder='Description' aria-label='Description' autocomplete='off'><input name='category' placeholder='Category, new or existing' aria-label='Category' list='category-names' autocomplete='off'><datalist id='category-names'>{options}</datalist><button type='submit'>Create</button></form>"
        none = "<div class='notice' id='no-match' hidden>No channel here matches. Press Enter to search artists and artworks.</div>"
        self.send_html(layout("Channels", f"{create}{view}<section class='channel-grid' data-select-kind='channels'>{cards or empty}</section>{none}{selection_bar('channels')}", action=action))

    def view(self, query_string: str) -> None:
        self.redirect("/?" + query_string if query_string else "/")

    def channel(self, channel_id: int) -> None:
        connection = db()
        channel = connection.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
        if not channel:
            self.send_error(404)
            return
        blocks = connection.execute("SELECT b.*, a.path AS asset_path, a.content_type AS asset_content_type, cb.channel_id AS parent_channel_id FROM blocks b JOIN channel_blocks cb ON cb.block_id = b.id LEFT JOIN assets a ON a.block_id = b.id WHERE cb.channel_id = ? ORDER BY cb.position", (channel_id,)).fetchall()
        categories = connection.execute("SELECT name FROM categories ORDER BY lower(name)").fetchall()
        targets = connection.execute("SELECT id, title, category, favorite FROM channels WHERE id != ? ORDER BY favorite DESC, lower(title)", (channel_id,)).fetchall()
        connection.close()
        block_view = self.cookie("block_view")
        if block_view not in BLOCK_VIEWS:
            block_view = BLOCK_VIEWS[0]
        grid = abc_grid(blocks) if block_view == "abc" else "".join(block_card(row) for row in blocks)
        empty = '<div class="notice">No imported blocks in this channel.</div>'
        view_switch = "<div class='view-switch' role='group' aria-label='Block view'><span class='view-label'>VIEW</span>" + "".join(f"<button type='button' data-view-option='{view}' aria-pressed='{'true' if view == block_view else 'false'}'>{view.upper()}</button>" for view in BLOCK_VIEWS) + "</div>"
        editable = "" if READ_ONLY else " contenteditable='plaintext-only' spellcheck='false'"
        category = channel["category"] or ""
        # Category: a chip in the facts line that opens a picker, instead of a form.
        if READ_ONLY:
            category_chip = f"<span>{esc(category or 'Uncategorized').upper()}</span>"
            category_picker = ""
        else:
            category_chip = f"<button type='button' class='fact-button' data-category-toggle aria-expanded='false' aria-label='Category: {esc(category or 'Uncategorized')}'><span data-category-label>{esc(category or 'Uncategorized').upper()}</span> ▾</button>"
            options = "".join(f"<button type='button' role='option' data-category-value='{esc(row['name'])}' aria-selected='{'true' if row['name'] == category else 'false'}'>{esc(row['name'])}</button>" for row in categories)
            category_picker = f"<div class='popover category-popover' id='category-popover' hidden><input type='search' class='popover-search' placeholder='Find or make a category' aria-label='Category' autocomplete='off'><div class='popover-list' role='listbox'><button type='button' role='option' data-category-value='' aria-selected='{'true' if not category else 'false'}'>Uncategorized</button>{options}</div></div>"
        updated = short_date(channel["updated_at"])
        updated_fact = f"<span aria-hidden='true'>·</span><span>UPDATED {updated}</span>" if updated else ""
        facts = f"<p class='channel-facts'><span>{esc(channel['visibility'] or 'unknown').upper()}</span><span aria-hidden='true'>·</span>{category_chip}<span aria-hidden='true'>·</span><span>{len(blocks)} {'BLOCK' if len(blocks) == 1 else 'BLOCKS'}</span>{updated_fact}</p>"
        title = f"<h1 class='channel-title' data-channel-field='title'{editable} aria-label='Channel name'>{title_markup(channel['title'] or channel['slug'])}</h1>"
        description = f"<p class='channel-description' data-channel-field='description'{editable} data-placeholder='Add a description' aria-label='Description'>{esc(channel['description'])}</p>" if not READ_ONLY or channel["description"] else ""
        # Read-only shows the star without a button; online every channel has one, so none.
        star = "" if ONLINE else f"<span class='icon-button star-button' aria-label='{'Favorite' if channel['favorite'] else 'Not a favorite'}'>{'★' if channel['favorite'] else '☆'}</span>" if READ_ONLY else f"<form method='post' action='/toggle-favorite'><input type='hidden' name='channel_id' value='{channel_id}'><button class='icon-button star-button' type='submit' aria-pressed='{'true' if channel['favorite'] else 'false'}' title='{'Remove from favorites' if channel['favorite'] else 'Add to favorites'}'>{'★' if channel['favorite'] else '☆'}</button></form>"
        menu = "" if READ_ONLY else "<details class='channel-menu'><summary class='icon-button' title='More' aria-label='More actions'>⋯</summary><div class='popover menu-popover'><button type='button' class='danger' data-delete-channel>DELETE CHANNEL…</button></div></details>"
        delete_dialog = "" if READ_ONLY else f"<dialog class='batch-dialog' id='delete-channel-dialog'><form method='post' action='/delete-channel'><input type='hidden' name='channel_id' value='{channel_id}'><p class='eyebrow'>DELETE CHANNEL</p><p class='batch-question'>Delete “{esc(channel['title'])}”?</p><p class='batch-hint'>Its blocks are deleted with their files, unless a block is also in another channel. This can’t be undone.</p><div class='batch-actions'><button type='button' data-dialog-cancel>CANCEL</button><button type='submit' class='danger'>DELETE CHANNEL</button></div></form></dialog>"
        heading = f"<section class='channel-heading' data-channel-id='{channel_id}'><div class='channel-topline'><a class='back' href='/'>← BACK</a><div class='channel-tools'>{star}{menu}</div></div>{facts}{title}{description}</section>"
        # One toolbar for the grid: view, select, add. It sticks under the top bar.
        add = "" if READ_ONLY else "<button type='button' class='select-button' data-add-toggle aria-expanded='false'>+ ADD</button>"
        add_panel = "" if READ_ONLY else "<div class='popover add-popover' id='add-popover' hidden><form data-add-form><textarea name='text' rows='3' placeholder='Paste a link or type text' aria-label='Link or text'></textarea><div class='add-actions'><label class='add-file'><input type='file' multiple hidden data-add-file>CHOOSE FILES…</label><span class='batch-hint'>⌘↩ adds. ⌘V on the page adds too.</span><button type='submit'>ADD</button></div><p class='batch-error' hidden></p></form></div>"
        toolbar = f"<div class='channel-toolbar'>{view_switch}<div class='toolbar-actions'>{select_button('blocks')}{add}{add_panel}</div></div>"
        # While a block is dragged, the channels to drop it on slide in from the side.
        target_cards = "".join(f"<div class='drop-channel' data-drop-channel='{row['id']}'><span>{'★ ' if row['favorite'] else ''}{esc(row['category'] or 'UNCATEGORIZED').upper()}</span><strong>{title_markup(row['title'])}</strong></div>" for row in targets)
        drag_shelf = f"<aside class='drag-shelf' aria-hidden='true'><p class='eyebrow'>DROP TO ADD TO</p><div class='drag-shelf-list'>{target_cards}</div></aside>" if targets and not READ_ONLY else ""
        body = f"{heading}{category_picker}{toolbar}<section class='block-grid' data-view='{block_view}' data-drop-channel='{channel_id}' data-select-kind='blocks'>{grid or empty}</section>{selection_bar('blocks')}{drag_shelf}{delete_dialog}"
        self.send_html(layout(channel["title"], body))

    def search(self, query_string: str) -> None:
        params = parse_qs(query_string)
        query = params.get("q", [""])[0].strip()[:200]
        page = params.get("page", ["1"])[0]
        page = int(page) if page.isdecimal() and len(page) < 7 else 1
        # Opened read-only: searching never changes or migrates the archive.
        connection = sqlite3.connect(f"{DATABASE.resolve().as_uri()}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            channels, blocks, memberships = search_archive(connection, query)
        finally:
            connection.close()
        pages = max(1, -(-len(blocks) // SEARCH_PAGE))
        page = min(max(page, 1), pages)

        def channels_of(block_id: int) -> str:
            links = "".join(f"<a href='/channel/{channel_id}'>{title_markup(name)}</a>" for channel_id, name in memberships.get(block_id, []))
            return f"<p class='block-channels'><span>IN</span>{links}</p>" if links else ""

        def favorite(row: sqlite3.Row) -> str:
            return "★ " if "favorite" in row.keys() and row["favorite"] else ""

        def category(row: sqlite3.Row) -> str:
            return (row["category"] if "category" in row.keys() else "") or ""

        cards = "".join(f"<a class='channel-card' href='/channel/{row['id']}'><span class='eyebrow'>{favorite(row)}{esc(category(row) or 'UNCATEGORIZED').upper()} · {row['block_count']} BLOCKS</span><h2>{title_markup(row['title'] or row['slug'])}</h2><p>{esc(row['description'])}</p></a>" for row in channels)
        grid = "".join(block_card(row, channels_of(row["id"])) for row in blocks[(page - 1) * SEARCH_PAGE:page * SEARCH_PAGE])

        def counted(number: int, word: str) -> str:
            return f"{number} {word}{'' if number == 1 else 's'}"

        if not query:
            summary = "Type an artist, an artwork or a channel name. You get what you have saved, then works from museums."
        elif not channels and not blocks:
            summary = "Nothing in the archive."
        else:
            summary = f"{counted(len(channels), 'channel')}, {counted(len(blocks), 'block')}."
        body = f"<section class='hero compact'><p class='eyebrow'>SEARCH</p><h1 class='search-title'>{esc(query) or 'Search archive'}</h1><p>{summary}</p></section>"
        if cards and page == 1:
            body += f"<h2 class='search-heading'>CHANNELS</h2><section class='channel-grid'>{cards}</section>"
        if grid:
            body += f"<h2 class='search-heading'>BLOCKS</h2><section class='block-grid'>{grid}</section>"
        if pages > 1:
            def link(number: int, label: str) -> str:
                return f"<a href='/search?q={quote(query, safe='')}&amp;page={number}'>{label}</a>" if 1 <= number <= pages else ""

            body += f"<nav class='search-pages' aria-label='Result pages'>{link(page - 1, '← PREVIOUS')}<span>PAGE {page} OF {pages}</span>{link(page + 1, 'NEXT →')}</nav>"
        if query:
            body += f"<section id='show-results' data-query='{esc(query)}'><h2 class='search-heading'>EXHIBITIONS</h2><p class='museum-status' role='status'>Searching Contemporary Art Library and Contemporary Art Daily…</p><div class='show-grid'></div><button class='museum-more' type='button' hidden></button></section>"
            body += f"<section id='museum-results' data-query='{esc(query)}'><h2 class='search-heading'>FROM MUSEUMS</h2><p class='museum-status' role='status'>Searching museums…</p><nav class='museum-artists' aria-label='Artists'></nav><section class='block-grid'></section><button class='museum-more' type='button' hidden>MORE</button></section>"
        self.send_html(layout(f"Search: {query}" if query else "Search", body, query))

    def museum_picture(self, path: str) -> None:
        url = museums.chicago_picture(path)
        if not url:
            self.send_error(404)
            return
        try:
            data, content_type = museums.download(url)
        except (OSError, ValueError):
            self.send_error(502)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=604800")
        self.end_headers()
        self.wfile.write(data)

    def show_search(self, query_string: str) -> None:
        query = parse_qs(query_string).get("q", [""])[0].strip()[:200]
        try:
            shows = MUSEUMS.shows(query)
        except (OSError, ValueError, LookupError, TypeError):
            self.send_json({"cards": "", "status": "Contemporary Art Library didn't answer. Search again in a moment."})
            return
        status = f"{len(shows)} exhibition{'' if len(shows) == 1 else 's'} with pictures." if shows else "No exhibitions found."
        self.send_json({"cards": "".join(show_card(show) for show in shows), "status": status})

    def exhibition(self, slug: str) -> None:
        """All the pictures Contemporary Art Library has of one exhibition."""
        if not re.fullmatch(r"[\w-]*\d+", slug, re.ASCII):
            self.send_error(404)
            return
        try:
            show, pictures, credit = MUSEUMS.show(slug)
        except (OSError, ValueError, LookupError, TypeError):
            self.send_html(layout("Exhibition", "<section class='notice'><h1>Could not open the exhibition</h1><p>Contemporary Art Library didn't answer. Go back and try again in a moment.</p></section>"), 502)
            return
        connection = sqlite3.connect(f"{DATABASE.resolve().as_uri()}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            cards = "".join(museum_card(work, saved_in(connection, work.page)) for work in pictures)
        finally:
            connection.close()
        name = show.title or show.artist or "Exhibition"
        facts = " · ".join(esc(part) for part in (show.venue, show.dates, f"{len(pictures)} pictures") if part)
        body = f"<section class='hero compact'><p class='eyebrow'>EXHIBITION</p><h1 class='search-title'>{esc(name)}</h1><p>{esc(show.artist) if show.title else ''}</p><p>{facts}</p><p class='block-channels'><a href='{esc(show.page)}' target='_blank' rel='noreferrer'>CONTEMPORARY ART LIBRARY ↗</a></p>{f'<p>{esc(credit)}</p>' if credit else ''}</section>"
        self.send_html(layout(name, body + f"<section class='block-grid'>{cards}</section>"))

    def museum_search(self, query_string: str) -> None:
        params = parse_qs(query_string)
        query = params.get("q", [""])[0].strip()[:200]
        page = params.get("page", ["1"])[0]
        page = max(1, int(page)) if page.isdecimal() and len(page) < 7 else 1
        works, silent, waiting = MUSEUMS.search(query)
        shown = works[(page - 1) * SEARCH_PAGE:page * SEARCH_PAGE]
        connection = sqlite3.connect(f"{DATABASE.resolve().as_uri()}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            cards = "".join(museum_card(work, saved_in(connection, work.page)) for work in shown)
        finally:
            connection.close()
        counts: dict[str, int] = {}
        for work in works:
            if work.artist and "," not in work.artist:
                counts[work.artist] = counts.get(work.artist, 0) + 1
        top = sorted(counts.items(), key=lambda item: -item[1])[:12]
        artists = "".join(f"<a href='/search?q={quote(name, safe='')}'>{esc(name)} <span>{number}</span></a>" for name, number in top) if len(top) > 1 else ""
        status = f"{len(works)} artwork{'' if len(works) == 1 else 's'} with a picture." if works else "No artworks with a picture found."
        if waiting:
            status += " Getting MoMA's collection for the first time; its works will appear here in a minute."
        if silent:
            status += f" No answer from {', '.join(silent)}."
        self.send_json({"cards": cards, "artists": artists, "status": status, "waiting": waiting, "more": page * SEARCH_PAGE < len(works)})

    def save_artwork(self, values: dict[str, list[str]]) -> None:
        """Saves a museum work, with its picture, artist and source, to a channel."""
        work = MUSEUMS.work(form_value(values, "key"))
        if not work:
            self.send_json({"message": "This result has expired. Search again, then save it."})
            return
        channel_id = int(form_value(values, "channel_id"))
        connection = db()
        try:
            name = require_channel(connection, channel_id)["title"] or "the channel"
            if connection.execute("SELECT 1 FROM blocks b JOIN channel_blocks cb ON cb.block_id = b.id WHERE b.source_url = ? AND cb.channel_id = ?", (work.page, channel_id)).fetchone():
                self.send_json({"message": f"Already in {name}.", "saved": saved_in(connection, work.page)})
                return
            try:
                data, content_type = museums.download(work.image)
            except (OSError, ValueError):
                self.send_json({"message": f"{work.museum} didn't send the picture. Try again, or open the source."})
                return
            title = f"{work.artist}, {work.title or 'Untitled'}" if work.artist else work.title or "Untitled"
            title += f" ({work.year})" if work.year else ""
            description = ". ".join(part.rstrip(".") for part in (work.medium, work.museum) if part)
            insert_file(connection, channel_id, data, content_type, re.sub(r"\W+", "-", fold(title)).strip("-")[:80], title[:300], description, work.page)
            connection.commit()
            self.send_json({"message": f"Saved to {name}.", "saved": saved_in(connection, work.page)})
        finally:
            connection.close()


def exit_with_parent(parent_pid: int) -> None:
    while True:
        time.sleep(2)
        if os.getppid() != parent_pid:
            os._exit(0)


if __name__ == "__main__":
    if os.getenv("ARENA_PARENT_PID"):
        threading.Thread(target=exit_with_parent, args=(int(os.environ["ARENA_PARENT_PID"]),), daemon=True).start()
    port = int(os.getenv("PORT", "8765"))
    print(f"Serving {DATABASE} at http://127.0.0.1:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
