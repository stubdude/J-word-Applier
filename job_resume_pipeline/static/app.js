(() => {
  const state = {
    items: [],
    tab: 'all',
  };

  const listEl = document.getElementById('list');
  const rowTpl = document.getElementById('row-template');
  const tabButtons = Array.from(document.querySelectorAll('nav.tabs button'));
  const searchInput = document.getElementById('search-input');
  const addBtn = document.getElementById('add-job-btn');
  const addDlg = document.getElementById('add-job-dialog');
  const addForm = document.getElementById('add-job-form');
  const ajCancel = document.getElementById('aj-cancel');
  const ajCompany = document.getElementById('aj-company');
  const ajRole = document.getElementById('aj-role');
  const ajLink = document.getElementById('aj-link');
  const ajMsg = document.getElementById('aj-msg');

  function setActiveTab(tab) {
    state.tab = tab;
    tabButtons.forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
    render();
  }

  function filteredItems() {
    const q = (searchInput?.value || '').trim().toLowerCase();
    if (state.tab === 'applied') {
      return state.items.filter(x => (x.status?.applied || (x.status?.status || '').toLowerCase() !== 'not applied'))
        .filter(x => matchQuery(x, q));
    }
    if (state.tab === 'today') {
      return state.items.filter(x => x.is_today).filter(x => matchQuery(x, q));
    }
    return state.items.filter(x => matchQuery(x, q));
  }

  function matchQuery(item, q) {
    if (!q) return true;
    const hay = [
      item.company || '',
      item.role || '',
      item.application_link || '',
      (item.resume_pdf && (item.resume_pdf.filename || '')) || '',
      (item.status && (item.status.notes || '')) || '',
    ].join(' ').toLowerCase();
    return hay.includes(q);
  }

  function el(tag, cls) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    return e;
  }

  function render() {
    listEl.innerHTML = '';
    const items = filteredItems();
    // Applied tab summary count
    if (state.tab === 'applied') {
      const summary = el('div', 'list-summary');
      summary.textContent = 'Total: ' + items.length;
      listEl.appendChild(summary);
    }
    if (!items.length) {
      const empty = el('div', 'empty');
      empty.textContent = 'No items to show';
      listEl.appendChild(empty);
      return;
    }
    for (const item of items) {
      const node = document.importNode(rowTpl.content, true);
      const root = node.querySelector('.row');
      root.dataset.link = item.application_link;

      node.querySelector('.company').textContent = item.company || '—';
      node.querySelector('.role').textContent = item.role || '—';

      const linkA = node.querySelector('.link');
      linkA.href = item.application_link;
      linkA.textContent = 'Application';

      const pdfA = node.querySelector('.pdf');
      if (item.resume_pdf && item.resume_pdf.url) {
        pdfA.href = item.resume_pdf.url;
        pdfA.textContent = item.resume_pdf.filename || 'PDF';
      } else {
        pdfA.textContent = 'No PDF';
        pdfA.classList.add('disabled');
        pdfA.removeAttribute('href');
      }

      const loc = node.querySelector('.location');
      if (item.location) {
        loc.textContent = item.location;
        loc.hidden = false;
      } else {
        loc.textContent = '';
        loc.hidden = true;
      }
    node.querySelector('.date').textContent = item.date || '';
    const todayBadge = node.querySelector('.today-badge');
    todayBadge.hidden = !item.is_today;

      // details removed

      const appliedCb = node.querySelector('.applied-checkbox');
      const statusSel = node.querySelector('.status-select');
      const notesInput = node.querySelector('.notes');
      const saveBtn = node.querySelector('.save');
      const delBtn = node.querySelector('.delete');
      const saved = node.querySelector('.saved');

      const currentStatus = (item.status && item.status.status) || 'Not Applied';
      appliedCb.checked = !!(item.status && item.status.applied);
      statusSel.value = currentStatus;
      notesInput.value = (item.status && item.status.notes) || '';

      // Sync checkbox ↔ status select
      appliedCb.addEventListener('change', () => {
        if (appliedCb.checked) {
          statusSel.value = 'Applied';
        } else if (statusSel.value === 'Applied') {
          statusSel.value = 'Not Applied';
        }
        doSave();
      });
      statusSel.addEventListener('change', () => {
        const v = (statusSel.value || '').toLowerCase();
        appliedCb.checked = v !== 'not applied';
        doSave();
      });

      function setSaving(val) {
        saveBtn.disabled = val;
      }

      function flashSaved() {
        saved.hidden = false;
        setTimeout(() => (saved.hidden = true), 1200);
      }

      let autoSaveTimer = null;
      async function doSave() {
        const body = {
          application_link: item.application_link,
          applied: appliedCb.checked,
          status: statusSel.value,
          notes: notesInput.value,
        };
        try {
          setSaving(true);
          const resp = await fetch('/api/status', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
          });
          if (!resp.ok) throw new Error('Save failed');
          const json = await resp.json();
          item.status = json.status || body;
          flashSaved();
        } catch (e) {
          alert('Failed to save status');
        } finally {
          setSaving(false);
        }
      }

      function scheduleAutoSave(delay) {
        clearTimeout(autoSaveTimer);
        autoSaveTimer = setTimeout(doSave, typeof delay === 'number' ? delay : 500);
      }

      // Autosave on notes typing and blur
      notesInput.addEventListener('input', () => scheduleAutoSave(600));
      notesInput.addEventListener('blur', () => doSave());

      // Manual save remains available
      saveBtn.addEventListener('click', () => { doSave(); });

      // Delete item
      delBtn.addEventListener('click', async () => {
        const confirmDel = confirm('Hide this position? This removes it from the list. Optionally also delete files.');
        if (!confirmDel) return;
        const alsoDeleteFiles = confirm('Delete associated PDF/TEX files as well?');
        try {
          const resp = await fetch('/api/delete', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ application_link: item.application_link, delete_files: alsoDeleteFiles }),
          });
          if (!resp.ok) throw new Error('Delete failed');
          // Remove from state and re-render
          state.items = state.items.filter(x => x.application_link !== item.application_link);
          render();
        } catch (e) {
          alert('Failed to delete');
        }
      });

      listEl.appendChild(node);
    }
  }

  async function load() {
    try {
      const resp = await fetch('/api/applications');
      const json = await resp.json();
      state.items = json.items || [];
      render();
    } catch (e) {
      listEl.innerHTML = '<div class="empty">Failed to load applications</div>';
    }
  }

  tabButtons.forEach(btn => {
    btn.addEventListener('click', () => setActiveTab(btn.dataset.tab));
  });
  if (searchInput) {
    searchInput.addEventListener('input', () => render());
  }

  // Add Job dialog wiring
  if (addBtn && addDlg && addForm) {
    addBtn.addEventListener('click', () => {
      ajMsg.textContent = '';
      ajCompany.value = '';
      ajRole.value = '';
      ajLink.value = '';
      addDlg.showModal();
      setTimeout(() => ajCompany.focus(), 50);
    });
    ajCancel?.addEventListener('click', () => addDlg.close());
    addForm.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      ajMsg.textContent = 'Submitting...';
      try {
        const body = {
          company: ajCompany.value.trim(),
          role: ajRole.value.trim(),
          application_link: ajLink.value.trim(),
        };
        const resp = await fetch('/api/add-job', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        const json = await resp.json();
        if (!resp.ok) throw new Error(json.error || 'Failed to add job');
        ajMsg.textContent = 'Added. Generating resume...';
        addDlg.close();
        await load();
        // Optionally, focus the newly added row by link
      } catch (e) {
        ajMsg.textContent = 'Error: ' + (e?.message || e);
      }
    });
  }

  load();
})();


