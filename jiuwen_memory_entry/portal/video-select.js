/* Optional enhancement for the three Portal model selects. No Swarm connection required. */
(() => {
  const node = (tag, css, text) => {
    const element = document.createElement(tag);
    element.className = css;
    if (text) element.textContent = text;
    return element;
  };
  function labelFor(item, selected) {
    const label = node('span', 'media-choice-label');
    if (item.icon) {
      const icon = node('img', 'media-choice-icon');
      icon.alt = '';
      icon.src = '/portal/assets/provider-' + item.icon + '.svg';
      label.append(icon);
    } else if (item.group) {
      const icon = node('span', 'media-choice-local', item.value === 'custom' ? '⚙' : '▤');
      icon.setAttribute('aria-hidden', 'true');
      label.append(icon);
    }
    label.append(node('span', '', item.label));
    if (selected && item.group && item.url) label.append(node('small', '', item.group));
    return label;
  }

  window.PortalVideoSelect = function (dialog, select, items, ui) {
    const searchable = !!items[0].group;
    const trigger = node('button', 'media-choice-trigger');
    const menu = node('div', 'media-choice-menu');
    const list = node('div', 'media-choice-list');
    const search = node('input', 'media-choice-query');
    const caption = select.getAttribute('aria-label');
    const focusTarget = searchable ? search : list;
    let active = -1, rows = [];
    trigger.type = 'button';
    trigger.id = select.id + '-trigger';
    trigger.setAttribute('aria-haspopup', 'listbox');
    trigger.setAttribute('aria-expanded', 'false');
    list.id = select.id + '-choices';
    list.setAttribute('role', 'listbox');
    list.setAttribute('aria-label', caption);
    list.tabIndex = -1;
    trigger.setAttribute('aria-controls', list.id);
    menu.hidden = true;
    if (searchable) {
      const bar = node('div', 'media-choice-search');
      search.type = 'search';
      search.placeholder = ui('搜索模型提供商', 'Search providers');
      search.setAttribute('aria-label', search.placeholder);
      search.setAttribute('role', 'combobox');
      search.setAttribute('aria-controls', list.id);
      search.setAttribute('aria-expanded', 'true');
      search.oninput = () => render(false);
      bar.append(search);
      menu.append(bar);
    }
    menu.append(list);
    function position() {
      const rect = trigger.getBoundingClientRect();
      const below = window.innerHeight - rect.bottom - 22;
      const above = rect.top - 22;
      const maxHeight = 450;
      const down = below >= Math.min(maxHeight, above);
      Object.assign(menu.style, {
        left: rect.left + 'px', width: rect.width + 'px',
        maxHeight: Math.max(120, Math.min(maxHeight, down ? below : above)) + 'px',
        top: down ? rect.bottom + 6 + 'px' : 'auto',
        bottom: down ? 'auto' : window.innerHeight - rect.top + 6 + 'px',
      });
    }
    function highlight(index, scroll) {
      if (rows[active]) rows[active].removeAttribute('data-active');
      active = index;
      const row = rows[index];
      if (!row) return focusTarget.removeAttribute('aria-activedescendant');
      row.setAttribute('data-active', 'true');
      focusTarget.setAttribute('aria-activedescendant', row.id);
      if (scroll) row.scrollIntoView({block:'nearest'});
    }
    function render(initial) {
      list.replaceChildren();
      rows = [];
      const query = search.value.trim().toLowerCase();
      let group, parent = list, selected = -1;
      for (const item of items) {
        if (item.option.hidden || ![item.label, item.keywords, item.group, item.value]
            .join(' ').toLowerCase().includes(query)) continue;
        if (item.group && item.group !== group) {
          group = item.group;
          parent = node('div', 'media-choice-group');
          parent.setAttribute('role', 'group');
          parent.setAttribute('aria-label', group);
          parent.append(node('div', 'media-choice-heading', group));
          list.append(parent);
        }
        const row = node('button', 'media-choice-row');
        const chosen = item.value === select.value;
        row.id = list.id + '-' + items.indexOf(item);
        row.type = 'button';
        row.tabIndex = -1;
        row.setAttribute('role', 'option');
        row.setAttribute('aria-selected', String(chosen));
        row.disabled = item.option.disabled;
        row.title = item.url || '';
        row.append(labelFor(item, false));
        if (chosen) {
          const check = node('span', 'media-choice-check');
          check.setAttribute('aria-hidden', 'true');
          row.append(check);
        }
        parent.append(row);
        if (row.disabled) continue;
        const index = rows.push(row) - 1;
        if (chosen) selected = index;
        row.onmouseenter = () => highlight(index, false);
        row.onmousedown = event => event.preventDefault();
        row.onclick = () => {
          close(true);
          if (select.value === item.value) return;
          select.value = item.value;
          select.onchange();
        };
      }
      if (!list.childElementCount) list.append(node('p', 'media-choice-empty',
        ui('没有匹配的模型提供商', 'No matching providers')));
      menu.scrollTop = 0;
      // Start at the first heading so the sticky search field never clips a plan label.
      highlight(initial && selected >= 0 ? selected : 0, false);
    }
    function close(restoreFocus = false) {
      if (menu.hidden) return;
      menu.hidden = true;
      trigger.setAttribute('aria-expanded', 'false');
      window.removeEventListener('resize', position);
      dialog.removeEventListener('scroll', position);
      if (restoreFocus) trigger.focus();
    }
    function open() {
      if (trigger.disabled) return;
      search.value = '';
      menu.hidden = false;
      trigger.setAttribute('aria-expanded', 'true');
      position();
      render(true);
      focusTarget.focus({preventScroll:true});
      window.addEventListener('resize', position);
      dialog.addEventListener('scroll', position);
    }
    trigger.onclick = () => menu.hidden ? open() : close(true);
    trigger.onkeydown = event => {
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        open();
      }
    };
    menu.onkeydown = event => {
      if (event.isComposing) return;
      if (event.key === 'Tab') return close(true);
      if (!['Escape','Enter','ArrowDown','ArrowUp'].includes(event.key)) return;
      event.preventDefault();
      event.stopPropagation();
      if (event.key === 'Escape') return close(true);
      if (event.key === 'Enter') return rows[active]?.click();
      if (rows.length) highlight((active + (event.key === 'ArrowUp' ? -1 : 1) + rows.length) % rows.length, true);
    };
    dialog.addEventListener('pointerdown', event => {
      if (!menu.hidden && !menu.contains(event.target) && !trigger.contains(event.target)) close();
    });
    dialog.addEventListener('close', () => close());
    select.parentElement.append(trigger, menu);
    if (select.labels?.length) select.labels[0].htmlFor = trigger.id;
    select.hidden = true;
    return () => {
      const current = items.find(item => item.value === select.value);
      trigger.disabled = select.disabled;
      if (trigger.disabled || select.parentElement.hidden) close();
      const title = current?.url ? current.label + ' · ' + current.group : current?.label;
      trigger.setAttribute('aria-label', caption + ' · ' + (title || ''));
      trigger.replaceChildren(current ? labelFor(current, true) : node('span', '', caption));
    };
  };
})();
