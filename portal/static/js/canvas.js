/**
 * Registration form for /register_service and /edit_service.
 * There are no service types: the owner says where the service runs (FABnet or a
 * public address) and whether it checks its users' FABRIC tokens itself. A FABnet
 * service gets one form on its page, called through the gateway; a public one is
 * only linked to. An owner whose service does not check tokens yet gets the code:
 * the generated Flask app (FABnet) or the token check on its own (public).
 */

let currentWidget = null;

// ── Where it runs, and whether it checks FABRIC tokens itself ──

function getHosting() {
    const checked = document.querySelector('input[name="hosting"]:checked');
    return checked ? checked.value : 'fabnet';
}

// Does the service check its users' FABRIC tokens itself? No: its owner gets the
// code to add (a public service: the token check; on FABnet: the Flask app, which has it)
function checksFabricTokens() {
    const checked = document.querySelector('input[name="fabric-auth"]:checked');
    return !!checked && checked.value === 'yes';
}

// link: a public service, which users open themselves (the portal only links to it);
// fabric_token: on FABnet, which browsers cannot reach, users call it from its page
// here, through the gateway
function getAuthMode() {
    return getHosting() === 'public' ? 'link' : 'fabric_token';
}

function submitLabel() {
    return window.EDIT_MODE ? 'Update Service' : 'Submit for review';
}

function applyMode() {
    const isPublic = getHosting() === 'public';
    const needsCode = !checksFabricTokens();
    document.getElementById('public-section').classList.toggle('d-none', !isPublic);
    document.getElementById('nodes-section').classList.toggle('d-none', isPublic);
    // The form on the service's page: FABnet only. The code to add: only if it is needed.
    document.getElementById('widget-section').classList.toggle('d-none', isPublic);
    document.getElementById('preview-section').classList.toggle('d-none', !needsCode);
    document.getElementById('fabric-auth-no-help').textContent = isPublic
        ? 'You get the token check to add to your service (below, and again after you submit).'
        : 'You get a small Flask app with the token check to run on your nodes (below, and again ' +
          'after you submit): it takes the requests and passes them to your service.';
    document.getElementById('preview-title').textContent = isPublic
        ? '4. The FABRIC token check to add' : '5. Your Flask app';
    document.getElementById('preview-help').textContent = isPublic
        ? 'Add this to your service so that only members of your service project can use it. You get ' +
          'it again after you submit.'
        : 'You get this code again after you submit, with the steps to set it up. It changes as you ' +
          'fill in step 4.';
    const endpointHelp = document.querySelector('.widget-endpoint-help');
    if (endpointHelp) {
        endpointHelp.textContent = needsCode
            ? 'Keep the default for the generated app, or enter the path your app will answer on.'
            : "The path of your API that the portal calls, e.g. /v1/measure. It gets the user's FABRIC " +
              'service token (Authorization: Bearer). Your nodes must also answer GET /health: the portal ' +
              'uses it to show whether the service is running.';
    }
    document.getElementById('register-btn').textContent = submitLabel();
    schedulePreview();
}

document.querySelectorAll('input[name="hosting"], input[name="fabric-auth"]')
    .forEach(r => r.addEventListener('change', applyMode));

// ── Live preview ──

let previewTimer = null;
let previewRequest = 0;   // only the answer to the latest request is shown

function schedulePreview() {
    if (previewTimer) clearTimeout(previewTimer);
    previewTimer = setTimeout(updatePreview, 400);
}

async function updatePreview() {
    const codeEl = document.getElementById('preview-code');
    const statusEl = document.getElementById('preview-status');
    if (!codeEl) return;

    if (checksFabricTokens()) return;   // nothing to add: the preview is hidden
    const isPublic = getHosting() === 'public';
    const collected = isPublic ? [] : collectWidgets();
    const validWidgets = collected.filter(w => w.endpoint && w.label);

    if (!isPublic && validWidgets.length === 0) {
        codeEl.textContent = 'Fill in step 4 to see the generated Flask code.';
        codeEl.classList.add('text-muted');
        statusEl.textContent = 'Idle';
        statusEl.className = 'badge bg-secondary me-2';
        return;
    }

    const nodes = getHosting() === 'fabnet' ? collectNodes() : [];
    const port = nodes.length > 0 ? nodes[0].port : 8080;

    statusEl.textContent = 'Updating...';
    statusEl.className = 'badge bg-info me-2';
    const mine = ++previewRequest;

    try {
        const resp = await fetch('/api/preview_template', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({widgets: validWidgets, port: port,
                                  hosting: getHosting(), fabric_auth: checksFabricTokens(),
                                  auth_mode: getAuthMode(), access_project_ids: previewProjects()})
        });
        const data = await resp.json();
        if (mine !== previewRequest) return;
        if (resp.ok) {
            codeEl.textContent = data.template;
            codeEl.classList.remove('text-muted');
            statusEl.textContent = 'Up to date';
            statusEl.className = 'badge bg-success me-2';
        } else {
            // e.g. a field name that cannot be used in code: say which
            statusEl.textContent = data.error || 'Error';
            statusEl.className = 'badge bg-danger me-2 text-wrap text-start';
        }
    } catch (e) {
        if (mine !== previewRequest) return;
        statusEl.textContent = 'Error';
        statusEl.className = 'badge bg-danger me-2';
    }
}

// ── The form users fill in (one widget) ──

function createWidgetCard() {
    removeWidget();

    // Always one input form; the endpoint defaults to the generated app's path
    const widgetId = 'w1';
    currentWidget = {
        id: widgetId,
        type: 'form',
        label: '',
        endpoint: '/api/service_config',
        method: 'GET',
        instructions: '',
        input_fields: [],
        output_fields: []
    };

    const card = document.createElement('div');
    card.className = 'card widget-config-card';
    card.dataset.widgetId = widgetId;

    card.innerHTML = `
        <div class="card-body">
            <div class="row g-3">
                <div class="col-md-5">
                    <label class="form-label" for="widget-label">Title of the form</label>
                    <input type="text" class="form-control widget-label" id="widget-label" maxlength="200"
                           placeholder="e.g. Run a measurement">
                    <div class="form-text">Shown above the form on the service's page.</div>
                </div>
                <div class="col-md-5">
                    <label class="form-label" for="widget-endpoint">Endpoint on your node</label>
                    <input type="text" class="form-control widget-endpoint" id="widget-endpoint" maxlength="200"
                           value="/api/service_config" placeholder="/api/service_config">
                    <div class="form-text widget-endpoint-help"></div>
                </div>
                <div class="col-md-2">
                    <label class="form-label" for="widget-method">Method</label>
                    <select class="form-select widget-method" id="widget-method">
                        <option value="GET" selected>GET</option>
                        <option value="POST">POST</option>
                    </select>
                </div>
                <div class="col-12">
                    <label class="form-label" for="widget-instructions">Instructions <span class="text-muted small">(optional)</span></label>
                    <textarea class="form-control widget-instructions" id="widget-instructions" rows="2" maxlength="2000"
                              placeholder="Shown to users above the form, e.g. what to enter and what they get back"></textarea>
                </div>
            </div>
            <hr class="my-3">
            <div class="form-label" id="input-fields-label"><strong>Fields users fill in</strong></div>
            <div id="input-fields-list" role="group" aria-labelledby="input-fields-label"></div>
            <button type="button" class="btn btn-sm btn-outline-secondary mt-2" id="add-field-btn">
                + Add a field
            </button>
            <div class="form-text mt-1">Each field is sent to your endpoint under its name. With none, users
                just press Submit.</div>
            <hr class="my-3">
            <div class="form-label" id="output-fields-label"><strong>Results shown to users</strong></div>
            <div id="output-fields-list" role="group" aria-labelledby="output-fields-label"></div>
            <button type="button" class="btn btn-sm btn-outline-secondary mt-2" id="add-output-btn">
                + Add a result
            </button>
            <div class="form-text mt-1">The values of your endpoint's JSON answer to show, each under its
                label. With none, the whole answer is shown as it is.</div>
        </div>
    `;

    card.querySelector('#add-field-btn').addEventListener('click', () => {
        addInputFieldRow(card.querySelector('#input-fields-list'));
    });
    card.querySelector('#add-output-btn').addEventListener('click', () => {
        addOutputFieldRow(card.querySelector('#output-fields-list'));
    });

    document.getElementById('widget-canvas').appendChild(card);
    schedulePreview();
    return card;
}

function removeWidget() {
    const card = document.querySelector('.widget-config-card');
    if (card) card.remove();
    currentWidget = null;
}

// The rows below are built from fixed HTML; what the owner typed (or saved earlier)
// is put in afterwards as a value, never as HTML.
function setValues(row, values) {
    for (const [selector, value] of Object.entries(values)) {
        row.querySelector(selector).value = value == null ? '' : value;
    }
}

// ── Input field rows ──

function addInputFieldRow(container, prefill) {
    const row = document.createElement('div');
    row.className = 'input-field-row mb-3 p-2 bg-light rounded';
    row.innerHTML = `
        <div class="d-flex gap-2 align-items-center mb-1">
            <input type="text" class="form-control form-control-sm field-name" maxlength="50"
                   placeholder="Name in code, e.g. start_time" aria-label="Field name, used in code" style="flex: 1;">
            <input type="text" class="form-control form-control-sm field-label" maxlength="200"
                   placeholder="Label users see" aria-label="Label users see" style="flex: 1;">
            <label class="form-check mb-0 small text-nowrap">
                <input type="checkbox" class="form-check-input field-required"> Required
            </label>
            <button type="button" class="btn btn-sm btn-outline-danger remove-field-btn" aria-label="Remove this field">&times;</button>
        </div>
        <input type="text" class="form-control form-control-sm field-help" maxlength="200"
               placeholder="Help text shown below the field (optional)" aria-label="Help text">
    `;
    if (prefill) {
        setValues(row, {'.field-name': prefill.name, '.field-label': prefill.label, '.field-help': prefill.help_text});
    }
    row.querySelector('.field-required').checked = !prefill || prefill.required !== false;
    row.querySelector('.remove-field-btn').addEventListener('click', () => { row.remove(); schedulePreview(); });
    container.appendChild(row);
    schedulePreview();
}

// ── Result rows ──

function addOutputFieldRow(container, prefill) {
    const row = document.createElement('div');
    row.className = 'output-field-row mb-3 p-2 bg-light rounded';
    row.innerHTML = `
        <div class="d-flex gap-2 align-items-center mb-1">
            <input type="text" class="form-control form-control-sm ofield-key" maxlength="50"
                   placeholder="Key in your JSON answer, e.g. latency_ms" aria-label="Key in your JSON answer" style="flex: 1;">
            <input type="text" class="form-control form-control-sm ofield-label" maxlength="200"
                   placeholder="Label users see" aria-label="Label users see" style="flex: 1;">
            <button type="button" class="btn btn-sm btn-outline-danger remove-ofield-btn" aria-label="Remove this result">&times;</button>
        </div>
        <input type="text" class="form-control form-control-sm ofield-description" maxlength="200"
               placeholder="Description shown above the result (optional)" aria-label="Description">
    `;
    if (prefill) {
        setValues(row, {'.ofield-key': prefill.key, '.ofield-label': prefill.label,
                        '.ofield-description': prefill.description});
    }
    row.querySelector('.remove-ofield-btn').addEventListener('click', () => { row.remove(); schedulePreview(); });
    container.appendChild(row);
    schedulePreview();
}

// ── Collect widget data ──

function collectWidgets() {
    if (!currentWidget) return [];
    const card = document.querySelector('.widget-config-card');
    if (!card) return [];

    currentWidget.label = card.querySelector('.widget-label').value.trim();
    currentWidget.endpoint = card.querySelector('.widget-endpoint').value.trim();
    currentWidget.method = card.querySelector('.widget-method').value;
    currentWidget.instructions = card.querySelector('.widget-instructions').value.trim();

    // Input fields
    currentWidget.input_fields = [];
    card.querySelectorAll('.input-field-row').forEach(row => {
        const name = row.querySelector('.field-name').value.trim();
        if (name) {
            currentWidget.input_fields.push({
                name,
                label: row.querySelector('.field-label').value.trim() || name,
                type: 'text',
                required: row.querySelector('.field-required').checked,
                help_text: row.querySelector('.field-help').value.trim()
            });
        }
    });

    // Output fields
    currentWidget.output_fields = [];
    card.querySelectorAll('.output-field-row').forEach(row => {
        const key = row.querySelector('.ofield-key').value.trim();
        if (key) {
            currentWidget.output_fields.push({
                key,
                label: row.querySelector('.ofield-label').value.trim() || key,
                description: row.querySelector('.ofield-description').value.trim()
            });
        }
    });

    return [currentWidget];
}

// ── Project management ──

// One service project per service, chosen by name from the service projects the
// user owns and saved by its ID.

const MY_SERVICE_PROJECTS = window.MY_SERVICE_PROJECTS || [];

function renderProjectChoices(selectedUuids) {
    const select = document.getElementById('svc-project');
    const current = (selectedUuids || [])[0] || '';
    savedProjects = selectedUuids || [];
    const addOption = (value, text) => {
        const option = document.createElement('option');
        option.value = value;
        option.textContent = text;
        select.appendChild(option);
    };
    if (MY_SERVICE_PROJECTS.length === 0 && !current) {
        addOption('', 'You do not own a service project');
        select.disabled = true;
        return;
    }
    const used = window.USED_PROJECTS || {};
    const free = MY_SERVICE_PROJECTS.filter(p => !used[p.uuid] || p.uuid === current);
    const taken = MY_SERVICE_PROJECTS.filter(p => used[p.uuid] && p.uuid !== current);
    if (!current && free.length !== 1) addOption('', free.length ? 'Choose a service project…'
        : 'Each of your service projects has a service: choose one to update it');
    if (window.EDIT_MODE) {
        // One service per project: those that have another service are greyed out
        for (const project of MY_SERVICE_PROJECTS) {
            addOption(project.uuid, used[project.uuid] && project.uuid !== current
                ? `${project.name} (already has a service: ${used[project.uuid].title})` : project.name);
            if (used[project.uuid] && project.uuid !== current) select.lastChild.disabled = true;
        }
    } else {
        // Registering: projects that can take a new service, then those whose service
        // can only be updated (choosing one offers its edit page instead of the form)
        const group = (label, projects, text) => {
            if (!projects.length) return;
            const optgroup = document.createElement('optgroup');
            optgroup.label = label;
            select.appendChild(optgroup);
            for (const project of projects) {
                addOption(project.uuid, text(project));
                optgroup.appendChild(select.lastChild);
            }
        };
        group('New service', free, p => p.name);
        group('Already has a service: update it', taken, p => `${p.name} (update ${used[p.uuid].title})`);
    }
    // The project a service already has stays selectable, even if it is not the user's own
    if (current && !MY_SERVICE_PROJECTS.some(p => p.uuid === current)) addOption(current, current);
    select.value = current || (free.length === 1 ? free[0].uuid : '');
    showUpdateInstead();
    // A service from before the one-project rule: say what choosing another project does
    const others = (selectedUuids || []).length - 1;
    if (others > 0) {
        const note = document.getElementById('svc-project-note');
        note.textContent = `This service also allows ${others} other project${others > 1 ? 's' : ''}, ` +
            'from before services were limited to one. They are kept unless you choose a different ' +
            'project here; then only the chosen one is allowed.';
        note.classList.remove('d-none');
    }
}

// Registering under a project that already has a service: that service can only be
// updated, so the rest of the form gives way to a link to its edit page
function showUpdateInstead() {
    if (window.EDIT_MODE) return;
    const project = document.getElementById('svc-project').value;
    const service = (window.USED_PROJECTS || {})[project];
    const box = document.getElementById('update-instead');
    const link = document.getElementById('update-instead-link');
    document.getElementById('new-service-steps').classList.toggle('d-none', !!service);
    box.classList.toggle('d-none', !service);
    if (!service) return;
    document.getElementById('update-instead-text').textContent =
        `This service project already has a service, ${service.title}. A service project has one ` +
        'service, so you can update it but not register a new one here. ' +
        (service.mine ? 'Changing where it runs or its address sends it for security review again.'
                      : 'You cannot update it (it was retired, or belongs to another project first): ' +
                        'request a new service project for a new service.');
    link.classList.toggle('d-none', !service.mine);
    link.href = `/edit_service/${encodeURIComponent(service.name)}`;
    link.textContent = `Update ${service.title}`;
}

function collectProjects() {
    const uuid = document.getElementById('svc-project').value;
    return uuid ? [uuid] : [];
}

// The projects the generated code should allow: what the service will have once
// saved. A service from before the one-project rule keeps all its projects while
// its first project is left as it is (as the portal does on save).
let savedProjects = [];

function previewProjects() {
    const chosen = collectProjects();
    if (savedProjects.length > 1 && chosen[0] === savedProjects[0]) return savedProjects;
    return chosen;
}

// ── Node management ──

function addNodeRow(prefill) {
    const container = document.getElementById('nodes-list');
    const row = document.createElement('div');
    row.className = 'node-row d-flex gap-2 align-items-center mb-2';
    row.innerHTML = `
        <input type="text" class="form-control form-control-sm node-name" maxlength="80"
               placeholder="Node name" aria-label="Node name" style="flex: 2;">
        <input type="text" class="form-control form-control-sm node-ipv6"
               placeholder="FABnet address (v6 or v4), e.g. 2602:fcfb:… or 10.128.…"
               aria-label="FABnet address" style="flex: 3;">
        <input type="number" class="form-control form-control-sm node-port"
               placeholder="Port" aria-label="Port" value="8080" min="1" max="65535" style="max-width: 100px;">
        <button type="button" class="btn btn-sm btn-outline-danger remove-node-btn" aria-label="Remove this node">&times;</button>
    `;
    if (prefill) setValues(row, {'.node-name': prefill.name, '.node-ipv6': prefill.ipv6, '.node-port': prefill.port});
    row.querySelector('.remove-node-btn').addEventListener('click', () => { row.remove(); schedulePreview(); });
    container.appendChild(row);
}

function collectNodes() {
    const rows = document.querySelectorAll('.node-row');
    const nodes = [];
    for (const row of rows) {
        const name = row.querySelector('.node-name').value.trim();
        const ipv6 = row.querySelector('.node-ipv6').value.trim();
        const port = parseInt(row.querySelector('.node-port').value);
        if (name && ipv6 && port) nodes.push({name, ipv6, port});
    }
    return nodes;
}

document.getElementById('add-node-btn').addEventListener('click', () => addNodeRow());

// ── Live preview triggers ──
document.getElementById('widget-canvas').addEventListener('input', schedulePreview);
document.getElementById('widget-canvas').addEventListener('change', schedulePreview);
document.getElementById('nodes-list').addEventListener('input', schedulePreview);
document.getElementById('svc-project').addEventListener('change', schedulePreview);
document.getElementById('svc-project').addEventListener('change', showUpdateInstead);

const copyBtn = document.getElementById('preview-copy-btn');
if (copyBtn) {
    copyBtn.addEventListener('click', () => {
        const code = document.getElementById('preview-code').textContent;
        navigator.clipboard.writeText(code).then(() => {
            copyBtn.textContent = 'Copied!';
            setTimeout(() => { copyBtn.textContent = 'Copy'; }, 2000);
        });
    });
}

// ── Edit mode ──

function loadServiceData(data) {
    document.getElementById('svc-title').value = data.title || data.name;
    document.getElementById('svc-name').value = data.name;
    document.getElementById('svc-name').readOnly = true;
    document.getElementById('svc-desc').value = data.description;
    document.getElementById('svc-details').value = data.details || '';
    document.getElementById('svc-allow-email').checked = !!data.allow_owner_email;
    document.getElementById('svc-color').value = data.icon_color;
    setTags(data.tags || []);
    showImage(data.image_url || null);
    document.getElementById('svc-link-url').value = data.link_url || '';

    renderProjectChoices(data.access_project_ids);
    for (const node of data.nodes) addNodeRow(node);
    if (data.nodes.length === 0) addNodeRow();

    if (!data.widgets || data.widgets.length === 0) {
        createWidgetCard();  // website links have none; keep a default if mode is switched
    } else {
        const w = data.widgets[0];
        const card = createWidgetCard();
        card.querySelector('.widget-label').value = w.label || '';
        card.querySelector('.widget-endpoint').value = w.endpoint || '';
        card.querySelector('.widget-method').value = w.method || 'GET';
        card.querySelector('.widget-instructions').value = w.instructions || '';

        if (w.input_fields) {
            const fieldsList = card.querySelector('#input-fields-list');
            if (fieldsList) {
                for (const field of w.input_fields) addInputFieldRow(fieldsList, field);
            }
        }
        if (w.output_fields) {
            const outList = card.querySelector('#output-fields-list');
            for (const of_ of w.output_fields) addOutputFieldRow(outList, of_);
        }
    }
    document.getElementById(`hosting-${data.hosting || 'fabnet'}`).checked = true;
    // Not asked when it was registered: a public service was reviewed as one that signs
    // its users in; a FABnet one got the generated app
    const checks = data.fabric_auth == null ? data.hosting === 'public' : data.fabric_auth;
    document.getElementById(checks ? 'fabric-auth-yes' : 'fabric-auth-no').checked = true;
    applyMode();
}

// Tags: chips in #svc-tags, typed into #svc-tag-input (Enter or comma adds one)
const MAX_TAGS = 6;
let serviceTags = [];

function currentTags() {
    addTag(document.getElementById('svc-tag-input').value);   // one typed but not added yet
    return serviceTags.slice();
}

function normalTag(text) {
    return (text || '').toLowerCase().trim().replace(/\s+/g, ' ').slice(0, 24);
}

function renderTags() {
    const box = document.getElementById('svc-tags');
    const input = document.getElementById('svc-tag-input');
    box.querySelectorAll('.tag-chip').forEach(chip => chip.remove());
    for (const tag of serviceTags) {
        const chip = document.createElement('span');
        chip.className = 'badge rounded-pill text-bg-light border tag-chip';
        chip.textContent = tag + ' ';
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'btn-close btn-close-sm ms-1 align-middle';
        remove.setAttribute('aria-label', `Remove tag ${tag}`);
        remove.addEventListener('click', () => { serviceTags = serviceTags.filter(t => t !== tag); renderTags(); });
        chip.appendChild(remove);
        box.insertBefore(chip, input);
    }
    input.disabled = serviceTags.length >= MAX_TAGS;
    // Suggest tags other services use, so the catalog's filters stay few
    const hints = document.getElementById('svc-tag-suggestions');
    hints.textContent = '';
    const typed = normalTag(input.value);
    const offer = (window.KNOWN_TAGS || []).filter(t => !serviceTags.includes(t) && (!typed || t.includes(typed))).slice(0, 8);
    if (!offer.length || input.disabled) return;
    hints.append('Used by other services: ');
    for (const tag of offer) {
        const link = document.createElement('a');
        link.href = '#';
        link.className = 'me-2';
        link.textContent = tag;
        link.addEventListener('click', e => { e.preventDefault(); addTag(tag); });
        hints.appendChild(link);
    }
}

function addTag(text) {
    const input = document.getElementById('svc-tag-input');
    const tag = normalTag(text);
    if (tag && !serviceTags.includes(tag) && serviceTags.length < MAX_TAGS) serviceTags.push(tag);
    input.value = '';
    renderTags();
}

function setTags(tags) {
    serviceTags = [];
    tags.forEach(t => { const tag = normalTag(t); if (tag && !serviceTags.includes(tag)) serviceTags.push(tag); });
    renderTags();
}

(function () {
    const input = document.getElementById('svc-tag-input');
    if (!input) return;
    input.addEventListener('keydown', e => {
        if (e.key === 'Enter' || e.key === ',') { e.preventDefault(); addTag(input.value); }
        else if (e.key === 'Backspace' && !input.value && serviceTags.length) { serviceTags.pop(); renderTags(); }
    });
    input.addEventListener('input', () => {
        if (input.value.includes(',')) input.value.split(',').forEach(addTag);
        else renderTags();
    });
    document.getElementById('svc-tags').addEventListener('click', () => input.focus());
    renderTags();
})();

// The card picture. The browser makes it at most 1280 x 720 and sends it as a data:
// URL with the form (the portal checks it and saves its own copy).
let imageChange;   // undefined: unchanged; null: removed; string: the new picture
let imageBusy = false;   // a chosen picture is still being made smaller

function showImage(src) {
    const img = document.getElementById('svc-image-img');
    if (!img) return;
    img.classList.toggle('d-none', !src);
    if (src) img.src = src; else img.removeAttribute('src');
    document.getElementById('svc-image-empty').classList.toggle('d-none', !!src);
    document.getElementById('svc-image-remove').classList.toggle('d-none', !src);
}

// The portal takes a picture of at most 900 000 characters as a data: URL; aim lower,
// leaving room for the rest of the form
const MAX_IMAGE_CHARS = 700000;

function loadPicture(file) {
    return new Promise((resolve, reject) => {
        const url = URL.createObjectURL(file);
        const img = new Image();
        img.onload = () => { URL.revokeObjectURL(url); resolve(img); };
        img.onerror = () => { URL.revokeObjectURL(url); reject(new Error('unreadable')); };
        img.src = url;
    });
}

function encodePicture(img, scale, quality) {
    const canvas = document.createElement('canvas');
    canvas.width = Math.max(1, Math.round(img.naturalWidth * scale));
    canvas.height = Math.max(1, Math.round(img.naturalHeight * scale));
    canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height);
    // Browsers that cannot write WebP give PNG instead: use JPEG then
    const webp = canvas.toDataURL('image/webp', quality);
    return webp.startsWith('data:image/webp') ? webp : canvas.toDataURL('image/jpeg', quality);
}

async function shrinkImage(file) {
    const img = await loadPicture(file);
    if (!img.naturalWidth || !img.naturalHeight) throw new Error('unreadable');
    // At most 1280 x 720; then lower quality, then smaller, until it is small enough
    let scale = Math.min(1, 1280 / img.naturalWidth, 720 / img.naturalHeight);
    for (let step = 0; step < 8; step++) {
        for (const quality of [0.85, 0.7, 0.55]) {
            const data = encodePicture(img, scale, quality);
            if (data.length <= MAX_IMAGE_CHARS) return data;
        }
        scale *= 0.75;
    }
    throw new Error('too large');
}

(function () {
    const input = document.getElementById('svc-image-input');
    if (!input) return;
    // What is shown is always what will be sent: only the latest choice counts, and a
    // file that cannot be used leaves the picture as it was
    let shown = window.SERVICE_DATA ? window.SERVICE_DATA.image_url || null : null;
    let pick = 0;
    input.addEventListener('change', async () => {
        const file = input.files[0];
        const mine = ++pick;
        if (!file) return;
        imageBusy = true;
        try {
            const data = await shrinkImage(file);
            if (mine !== pick) return;
            imageChange = shown = data;
            showImage(data);
        } catch (e) {
            if (mine !== pick) return;
            input.value = '';
            showImage(shown);
            fieldError(input, e.message === 'too large'
                ? 'That picture is too detailed to make small enough. Please choose another.'
                : 'That file could not be read as a picture.');
        } finally {
            if (mine === pick) imageBusy = false;
        }
    });
    document.getElementById('svc-image-remove').addEventListener('click', () => {
        pick++;
        imageBusy = false;
        shown = null;
        imageChange = null;
        input.value = '';
        showImage(null);
    });
})();

// ── Initialize ──

if (window.EDIT_MODE && window.SERVICE_DATA) {
    loadServiceData(window.SERVICE_DATA);
} else {
    renderProjectChoices([]);
    addNodeRow();
    createWidgetCard();
    applyMode();
}

// ── Field errors: shown on the field itself, which is scrolled into view ──

function clearFieldErrors() {
    document.querySelectorAll('.is-invalid').forEach(el => el.classList.remove('is-invalid'));
    document.querySelectorAll('.field-error').forEach(el => el.remove());
    document.getElementById('register-error').classList.add('d-none');
}

function fieldError(el, msg) {
    el.classList.add('is-invalid');
    const anchor = el.closest('.node-row, .input-group, .input-field-row, .output-field-row') || el;
    const note = document.createElement('div');
    note.className = 'field-error text-danger small mt-1';
    note.textContent = msg;
    anchor.after(note);
    el.scrollIntoView({behavior: 'smooth', block: 'center'});
    el.focus({preventScroll: true});
    // Once the user starts fixing it, the mark goes away
    const clear = () => { el.classList.remove('is-invalid'); note.remove(); };
    el.addEventListener('input', clear, {once: true});
    el.addEventListener('change', clear, {once: true});
}

// ── Service name → address ──
// The user types a name ("FABRIC LLM Service"); the address of the service's page
// ("fabric-llm-service") is filled in from it until they change the address themselves.

const SERVICE_NAME_RE = /^[a-z0-9][a-z0-9-]{1,48}[a-z0-9]$/;
let addressEdited = false;

function addressFromName(name) {
    return name.toLowerCase().normalize('NFKD').replace(/[^a-z0-9]+/g, '-')
        .replace(/^-+/, '').slice(0, 50).replace(/-+$/, '');
}

document.getElementById('svc-title').addEventListener('input', (e) => {
    if (window.EDIT_MODE || addressEdited) return;
    document.getElementById('svc-name').value = addressFromName(e.target.value);
});
document.getElementById('svc-name').addEventListener('input', (e) => {
    addressEdited = e.target.value.trim() !== '';
});

// Is the address free? Asked while the owner types, so they do not find out on submit.
let nameCheckTimer = null;
let nameCheck = 0;

function checkAddress() {
    const status = document.getElementById('svc-name-status');
    if (window.EDIT_MODE || !status) return;
    clearTimeout(nameCheckTimer);
    status.textContent = '';
    const name = document.getElementById('svc-name').value.trim().toLowerCase();
    if (!SERVICE_NAME_RE.test(name)) return;
    const mine = ++nameCheck;
    nameCheckTimer = setTimeout(async () => {
        try {
            const resp = await fetch(`/api/service_name_available?name=${encodeURIComponent(name)}`);
            const data = await resp.json();
            if (mine !== nameCheck || !resp.ok) return;
            status.textContent = data.available ? 'This address is free.' : 'This address is already taken.';
            status.className = data.available ? 'text-success' : 'text-danger';
        } catch (e) { /* the portal checks again on submit */ }
    }, 500);
}

document.getElementById('svc-title').addEventListener('input', checkAddress);
document.getElementById('svc-name').addEventListener('input', checkAddress);

// ── Leaving with unsaved changes ──
let formDirty = false;
document.querySelector('main, body').addEventListener('input', () => { formDirty = true; });
window.addEventListener('beforeunload', (e) => {
    if (formDirty) { e.preventDefault(); e.returnValue = ''; }
});

// The first problem with the node rows as [field, message], or null
function nodeProblem() {
    const rows = [...document.querySelectorAll('.node-row')];
    if (rows.length === 0) return [document.getElementById('add-node-btn'), 'Please add at least one node.'];
    for (const row of rows) {
        const name = row.querySelector('.node-name');
        const address = row.querySelector('.node-ipv6');
        const port = row.querySelector('.node-port');
        const value = address.value.trim();
        if (!name.value.trim()) return [name, 'Give this node a name, e.g. the name it has in your slice.'];
        if (!value) return [address, "Enter the node's FABnet address (FABnetv6 or FABNetv4)."];
        const isV4 = /^\d{1,3}(\.\d{1,3}){3}$/.test(value);
        if (!isV4 && !value.includes(':')) {
            return [address, "That is not an IP address. Enter the node's FABnet address, " +
                             'e.g. 2602:fcfb:… (FABnetv6) or 10.128.… (FABNetv4).'];
        }
        const portNumber = parseInt(port.value);
        if (!(portNumber >= 1 && portNumber <= 65535)) return [port, 'Enter the port your app listens on (1 to 65535).'];
    }
    return null;
}

// ── Register / Update ──

// Open a tab now, while the click still counts (browsers block tabs opened later),
// and point it at the security review form once the service is saved.
function openReviewTab() {
    return window.REVIEW_TICKET_AUTO ? null : window.open('about:blank', '_blank');
}

function showReviewForm(tab, formUrl) {
    if (!tab) return false;
    if (formUrl) { tab.location.href = formUrl; return !tab.closed; }
    tab.close();
    return false;
}

// The form field a problem reported by the portal is about ("field" in its answer:
// project, title, description, details, link_url, endpoint, label, nodes, node:<row>:<part>)
function fieldFor(field) {
    if (!field) return null;
    const byName = {
        service_name: '#svc-name', project: '#svc-project', title: '#svc-title',
        description: '#svc-desc', details: '#svc-details', link_url: '#svc-link-url', tags: '#svc-tag-input', image: '#svc-image-input',
        endpoint: '.widget-endpoint', label: '.widget-label', nodes: '#add-node-btn'
    };
    if (byName[field]) return document.querySelector(byName[field]);
    const node = /^node:(\d+):(name|address|port)$/.exec(field);
    if (node) {
        // Rows that are not filled in are not sent, so count only the ones that were
        const rows = [...document.querySelectorAll('.node-row')].filter(row =>
            row.querySelector('.node-name').value.trim() && row.querySelector('.node-ipv6').value.trim()
            && parseInt(row.querySelector('.node-port').value));
        const row = rows[parseInt(node[1])];
        const part = {name: '.node-name', address: '.node-ipv6', port: '.node-port'}[node[2]];
        return row ? row.querySelector(part) : null;
    }
    return null;
}

document.getElementById('register-btn').addEventListener('click', async () => {
    const errorDiv = document.getElementById('register-error');
    clearFieldErrors();

    const titleInput = document.getElementById('svc-title');
    const nameInput = document.getElementById('svc-name');
    const title = titleInput.value.trim();
    const serviceName = nameInput.value.trim().toLowerCase();
    const description = document.getElementById('svc-desc').value.trim();
    const details = document.getElementById('svc-details').value.trim();
    const hosting = getHosting();
    const nodes = hosting === 'fabnet' ? collectNodes() : [];
    const accessProjects = collectProjects();
    const iconColor = document.getElementById('svc-color').value;
    const authMode = getAuthMode();
    const linkInput = document.getElementById('svc-link-url');
    const linkUrl = hosting === 'public' ? linkInput.value.trim() : '';
    const showError = (msg) => {
        errorDiv.textContent = msg;
        errorDiv.classList.remove('d-none');
        errorDiv.scrollIntoView({behavior: 'smooth', block: 'center'});
    };

    if (accessProjects.length === 0) {
        fieldError(document.getElementById('svc-project'),
                   MY_SERVICE_PROJECTS.length === 0
                       ? 'You need a service project first: request one with the link above.'
                       : 'Please choose the service project this service belongs to.');
        return;
    }
    if (!title) { fieldError(titleInput, 'Please give your service a name.'); return; }
    if (!SERVICE_NAME_RE.test(serviceName)) {
        fieldError(nameInput, 'Use lowercase letters, numbers and hyphens: 3 to 50 characters, ' +
                              'starting and ending with a letter or number. Example: fabric-llm-service');
        return;
    }
    if (hosting === 'fabnet') {
        const problem = nodeProblem();
        if (problem) { fieldError(problem[0], problem[1]); return; }
    } else {
        if (!linkUrl) { fieldError(linkInput, "Please enter the service's address."); return; }
        if (!linkUrl.startsWith('https://')) {
            fieldError(linkInput, 'The address must start with https://: users send their FABRIC token to it.');
            return;
        }
    }

    let collectedWidgets = [];
    if (authMode === 'fabric_token') {
        const card = document.querySelector('.widget-config-card');
        collectedWidgets = collectWidgets();
        if (!collectedWidgets[0].label) {
            fieldError(card.querySelector('.widget-label'), 'Give the form a title, e.g. what it does for the user.');
            return;
        }
        if (!collectedWidgets[0].endpoint.startsWith('/')) {
            fieldError(card.querySelector('.widget-endpoint'),
                       'The endpoint must be a path starting with /, e.g. /api/service_config.');
            return;
        }
        // Names go into the generated code and into the calls to the service
        const code = /^[A-Za-z_][A-Za-z0-9_]{0,49}$/;
        for (const input of card.querySelectorAll('.field-name, .ofield-key')) {
            const value = input.value.trim();
            if (value && !code.test(value)) {
                fieldError(input, 'Use letters, digits and _ only, not starting with a digit ' +
                                  '(e.g. start_time). The label next to it can be any text.');
                return;
            }
        }
    }

    const isEdit = window.EDIT_MODE;
    const btn = document.getElementById('register-btn');
    if (imageBusy) {
        showError('The card picture is still being prepared. Please try again in a moment.');
        return;
    }
    const payload = {
        service_name: serviceName, title, description, details, nodes,
        allow_owner_email: document.getElementById('svc-allow-email').checked,
        access_project_ids: accessProjects, icon_color: iconColor, tags: currentTags(),
        widgets: collectedWidgets, hosting, fabric_auth: checksFabricTokens(),
        auth_mode: authMode, link_url: linkUrl
    };
    // The card picture: sent only when it was changed (null removes it)
    if (imageChange !== undefined) payload.image = imageChange;
    const send = () => fetch(isEdit ? '/api/update_service' : '/api/register_service', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload)
    });

    // A new service is always reviewed; an edit only if where it runs changed (the
    // page it goes to then links to the form)
    const tab = isEdit ? null : openReviewTab();
    btn.disabled = true;
    btn.textContent = isEdit ? 'Updating...' : 'Submitting...';

    // An answer that is not the portal's JSON (the request was too large for the web
    // server, or a proxy failed) still gets a useful message
    const answer = async resp => {
        try { return await resp.json(); } catch (e) {
            return {error: resp.status === 413
                ? 'The form is too large to send: choose a smaller card picture.'
                : `The portal answered with an error (${resp.status}). Please try again.`};
        }
    };
    try {
        let resp = await send();
        let data = await answer(resp);
        if (resp.status === 409 && data.confirm_review) {
            // Nothing was saved: the change takes a listed service off the list until it
            // is approved again, so its owner decides
            if (!confirm(`${data.error}\n\nSave the change and send the service for review again?`)) return;
            payload.confirm_review = true;
            resp = await send();
            data = await answer(resp);
        }
        if (resp.ok) {
            formDirty = false;
            showReviewForm(tab, data.review_form_url);
            const success = `/register_service/success/${encodeURIComponent(serviceName)}`;
            window.location.href = isEdit && !data.review_needed ? '/my_services' : success;
            return;
        }
        if (tab) tab.close();
        const field = fieldFor(data.field);
        if (field) {
            fieldError(field, data.error);
        } else {
            showError(data.error || 'Operation failed.');
        }
    } catch (e) {
        if (tab) tab.close();
        showError('Could not reach the portal. Please check your connection and try again.');
    } finally {
        btn.disabled = false;
        btn.textContent = submitLabel();
    }
});

