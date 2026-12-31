// static/app.js - AAS Restaurant v3 Full-Stack Operations Console (Zero Mock Data)

let currentThreadId = 'cust_session_1';
let authToken = localStorage.getItem('aas_staff_token') || null;
let currentUser = null;
let isSending = false;

const chatArea = document.getElementById('chatArea');
const userInput = document.getElementById('userInput');
const sendBtn = document.getElementById('sendBtn');
const threadIdSelect = document.getElementById('threadIdSelect');

if (window.mermaid) {
    mermaid.initialize({ startOnLoad: false, theme: 'dark', securityLevel: 'loose', flowchart: { useMaxWidth: true, htmlLabels: true } });
}

function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text == null ? '' : String(text);
    return div.innerHTML;
}

function formatBotMarkdown(text) {
    let html = escapeHtml(text);
    html = html.replace(/```([\s\S]*?)```/g, '<pre style="white-space:pre-wrap;background:rgba(0,0,0,0.25);padding:6px;border-radius:6px;margin:4px 0;"><code>$1</code></pre>');
    html = html.replace(/`([^`\n]+)`/g, '<code style="background:rgba(255,255,255,0.08);padding:1px 4px;border-radius:4px;">$1</code>');
    html = html.replace(/^###\s+(.+)$/gm, '<strong>$1</strong>');
    html = html.replace(/^##\s+(.+)$/gm, '<strong>$1</strong>');
    html = html.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    html = html.replace(/\*([^*\n]+)\*/g, '<em>$1</em>');
    html = html.replace(/^\s*[-*]\s+(.+)$/gm, '• $1');
    html = html.replace(/\n/g, '<br>');
    return html;
}

function money(val) {
    const num = Number(val || 0);
    return `₹${Number.isInteger(num) ? num : num.toFixed(2)}`;
}

function showToast(msg, isErr = false) {
    const el = document.getElementById('toast');
    el.textContent = msg;
    el.style.borderColor = isErr ? 'rgba(239,68,68,0.75)' : 'rgba(16,185,129,0.75)';
    el.style.display = 'block';
    clearTimeout(window._toastTimer);
    window._toastTimer = setTimeout(() => { el.style.display = 'none'; }, 3500);
}

async function apiFetch(url, options = {}) {
    const headers = Object.assign({ 'Content-Type': 'application/json' }, options.headers || {});
    if (authToken) headers['Authorization'] = `Bearer ${authToken}`;
    const res = await fetch(url, Object.assign({}, options, { headers }));
    let data = {};
    try { data = await res.json(); } catch (_) {}
    return { ok: res.ok, status: res.status, data };
}

function statusBadge(status) {
    const s = String(status || '').toUpperCase();
    if (['APPROVED', 'CONFIRMED', 'PAID', 'COMPLETED', 'SERVED', 'DELIVERED', 'READY', 'AVAILABLE', 'RESOLVED'].includes(s))
        return `<span class="badge badge-ok">${escapeHtml(s)}</span>`;
    if (['PENDING_APPROVAL', 'PENDING', 'PAYMENT_PENDING', 'CASH_DUE_AT_COUNTER', 'REFUND_PENDING', 'PREPARING', 'ACCEPTED', 'CANCEL_REQUESTED', 'RESERVED', 'PARTIALLY_REFUNDED'].includes(s))
        return `<span class="badge badge-warn">${escapeHtml(s)}</span>`;
    if (['REJECTED', 'CANCELLED', 'PAYMENT_FAILED', 'PAYMENT_EXPIRED', 'REFUND_FAILED', 'CRITICAL', 'OCCUPIED', 'ESCALATED', 'OPEN'].includes(s))
        return `<span class="badge badge-danger">${escapeHtml(s)}</span>`;
    return `<span class="badge badge-info">${escapeHtml(s)}</span>`;
}

// ==================== INIT ====================
document.addEventListener('DOMContentLoaded', async () => {
    currentThreadId = threadIdSelect.value;

    sendBtn.addEventListener('click', sendMessage);
    userInput.addEventListener('keypress', (e) => { if (e.key === 'Enter') sendMessage(); });
    threadIdSelect.addEventListener('change', () => {
        currentThreadId = threadIdSelect.value;
        loadThreadHistory(currentThreadId);
        refreshCustomerOrders();
    });

    document.querySelectorAll('.ops-tab').forEach(btn => {
        btn.addEventListener('click', () => switchOpsTab(btn.dataset.tab));
    });

    document.getElementById('openLoginBtn').addEventListener('click', () => {
        document.getElementById('loginModal').style.display = 'flex';
    });
    document.getElementById('closeLoginBtn').addEventListener('click', () => {
        document.getElementById('loginModal').style.display = 'none';
    });
    document.getElementById('submitLoginBtn').addEventListener('click', doLogin);
    document.getElementById('loginPassword').addEventListener('keypress', (e) => { if (e.key === 'Enter') doLogin(); });
    document.getElementById('resetDbBtn').addEventListener('click', resetSystem);

    await checkAuth();
    refreshMenu();
    loadTables();
    loadThreadHistory(currentThreadId);
    refreshCustomerOrders();
});

function switchOpsTab(tab) {
    document.querySelectorAll('.ops-tab').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
    document.querySelectorAll('.tab-pane').forEach(p => p.classList.toggle('active', p.id === `pane-${tab}`));
    if (tab === 'menu') refreshMenu();
    if (tab === 'overview') loadAnalytics();
    if (tab === 'approvals') loadApprovals();
    if (tab === 'orders') refreshOrders();
    if (tab === 'kitchen') loadKitchen();
    if (tab === 'complaints') loadComplaints();
    if (tab === 'payments') loadPayments();
    if (tab === 'tables') loadTables();
    if (tab === 'admin') { loadAdminData(); renderDiagram(); }
}

// ==================== AUTH ====================
async function checkAuth() {
    const { ok, data } = await apiFetch('/auth/me');
    if (ok && data.authenticated) {
        currentUser = data.user;
        renderAuthBar();
        document.getElementById('staffInventoryTools').style.display = ['ADMIN', 'MANAGER'].includes(currentUser.role) ? 'block' : 'none';
        refreshAllStaffViews();
    } else {
        currentUser = null;
        renderAuthBar();
        document.getElementById('staffInventoryTools').style.display = 'none';
    }
}

function renderAuthBar() {
    const area = document.getElementById('authArea');
    if (currentUser) {
        area.innerHTML = `
            <span class="role-pill"><i class="fa-solid fa-user-check"></i> ${escapeHtml(currentUser.username)} (${escapeHtml(currentUser.role)})</span>
            <button class="btn btn-small" onclick="doLogout()"><i class="fa-solid fa-right-from-bracket"></i> Logout</button>
        `;
    } else {
        area.innerHTML = `<button id="openLoginBtn" class="btn btn-primary btn-small" onclick="document.getElementById('loginModal').style.display='flex'"><i class="fa-solid fa-lock"></i> Staff Login</button>`;
    }
}

async function doLogin() {
    const username = document.getElementById('loginUsername').value.trim();
    const password = document.getElementById('loginPassword').value;
    const errEl = document.getElementById('loginError');
    errEl.style.display = 'none';
    const { ok, data } = await apiFetch('/auth/login', {
        method: 'POST',
        body: JSON.stringify({ username, password }),
    });
    if (!ok) {
        errEl.textContent = data.detail || 'Login failed.';
        errEl.style.display = 'block';
        return;
    }
    authToken = data.token;
    localStorage.setItem('aas_staff_token', authToken);
    currentUser = data.user;
    document.getElementById('loginModal').style.display = 'none';
    document.getElementById('loginPassword').value = '';
    showToast(`Signed in as ${currentUser.username} (${currentUser.role})`);
    renderAuthBar();
    document.getElementById('staffInventoryTools').style.display = ['ADMIN', 'MANAGER'].includes(currentUser.role) ? 'block' : 'none';
    refreshAllStaffViews();
}

async function doLogout() {
    await apiFetch('/auth/logout', { method: 'POST' });
    authToken = null;
    currentUser = null;
    localStorage.removeItem('aas_staff_token');
    renderAuthBar();
    document.getElementById('staffInventoryTools').style.display = 'none';
    showToast('Signed out.');
}

function refreshAllStaffViews() {
    if (!currentUser) return;
    refreshMenu();
    loadTables();
    refreshOrders();
    loadKitchen();
    if (['MANAGER', 'ADMIN'].includes(currentUser.role)) {
        loadAnalytics();
        loadApprovals();
        loadComplaints();
        loadPayments();
        loadAdminData();
    }
}

// ==================== CUSTOMER CHAT ====================
function applyQuickPrompt(text) {
    userInput.value = text;
    userInput.focus();
}

function appendMessage(sender, htmlOrText) {
    const isBot = sender === 'bot';
    const div = document.createElement('div');
    div.className = `message ${isBot ? 'bot-message' : 'user-message'}`;
    div.innerHTML = `
        <div class="msg-avatar">${isBot ? '<i class="fa-solid fa-robot"></i>' : '<i class="fa-solid fa-user"></i>'}</div>
        <div class="msg-content-wrapper">
            <div class="msg-sender">${isBot ? 'AAS Restaurant' : 'Customer'}</div>
            <div class="msg-text">${isBot ? htmlOrText : escapeHtml(htmlOrText)}</div>
        </div>
    `;
    chatArea.appendChild(div);
    chatArea.scrollTop = chatArea.scrollHeight;
}

async function loadThreadHistory(threadId) {
    const welcome = `Welcome! Active session: <strong>${escapeHtml(threadId)}</strong>. I support English, Hindi, Hinglish, typo matching, dine-in tables, sandbox payments, and food-safety escalation.`;
    const { ok, data } = await apiFetch(`/history/${encodeURIComponent(threadId)}`);
    chatArea.innerHTML = '';
    appendMessage('bot', welcome);
    if (ok && Array.isArray(data.messages)) {
        data.messages.forEach(m => appendMessage(m.sender, m.sender === 'bot' ? formatBotMarkdown(m.text) : m.text));
    }
}

async function sendMessage() {
    if (isSending) return;
    const text = userInput.value.trim();
    if (!text) return;
    isSending = true;
    sendBtn.disabled = true;
    userInput.disabled = true;
    appendMessage('user', text);
    userInput.value = '';

    const typingId = 'typing_' + Date.now();
    const tDiv = document.createElement('div');
    tDiv.id = typingId;
    tDiv.className = 'message bot-message';
    tDiv.innerHTML = `<div class="msg-avatar"><i class="fa-solid fa-robot"></i></div><div class="msg-content-wrapper"><div class="msg-text"><div class="typing-indicator"><div class="typing-dot"></div><div class="typing-dot"></div><div class="typing-dot"></div></div></div></div>`;
    chatArea.appendChild(tDiv);
    chatArea.scrollTop = chatArea.scrollHeight;

    try {
        const { ok, data } = await apiFetch('/chat', {
            method: 'POST',
            body: JSON.stringify({ thread_id: currentThreadId, message: text }),
        });
        document.getElementById(typingId)?.remove();
        if (!ok) {
            appendMessage('bot', `❌ ${escapeHtml(data.detail || 'Error communicating with backend.')}`);
            return;
        }
        appendMessage('bot', formatBotMarkdown(data.response || ''));
        if (data.requires_manager) {
            appendMessage('bot', `<strong>⚠️ System Alert:</strong> Order #${data.order_id} submitted for Manager HITL approval.`);
        }
        refreshMenu();
        refreshCustomerOrders();
        loadTables();
        if (currentUser) refreshAllStaffViews();
    } catch (e) {
        document.getElementById(typingId)?.remove();
        appendMessage('bot', '❌ Network error.');
    } finally {
        isSending = false;
        sendBtn.disabled = false;
        userInput.disabled = false;
        userInput.focus();
    }
}

async function refreshCustomerOrders() {
    const el = document.getElementById('customerOrdersList');
    const { ok, data } = await apiFetch(`/my-orders/${encodeURIComponent(currentThreadId)}`);
    if (!ok || !data.orders || data.orders.length === 0) {
        el.innerHTML = '<div style="font-size:0.75rem;color:var(--text-muted);">No orders in this session yet.</div>';
        return;
    }
    el.innerHTML = data.orders.map(o => `
        <div class="mini-order-item">
            <div>
                <strong>#${o.order_id}</strong> ${statusBadge(o.status)} ${statusBadge(o.payment_status)}
                <div style="color:var(--text-muted);font-size:0.72rem;">${o.items.map(i => `${escapeHtml(i.name)} x${i.qty}`).join(', ')} • <strong>${money(o.final_total || o.total_price)}</strong>${o.table_number ? ` • Table ${escapeHtml(o.table_number)}` : ''}</div>
            </div>
            <div style="display:flex;gap:4px;flex-wrap:wrap;">
                ${o.payment_status !== 'PAID' && !['CANCELLED', 'REJECTED'].includes(o.status) ? `
                    <button class="btn btn-primary btn-small" onclick="openUpiQrPayment(${o.order_id})"><i class="fa-solid fa-qrcode"></i> Pay Online (UPI)</button>
                    <button class="btn btn-success btn-small" onclick="selectCashAtCounter(${o.order_id})"><i class="fa-solid fa-money-bill-wave"></i> Cash at Counter</button>
                ` : ''}
                ${!['CANCELLED', 'COMPLETED', 'DELIVERED', 'SERVED', 'REJECTED'].includes(o.status) ? `<button class="btn btn-danger btn-small" onclick="customerCancel(${o.order_id})">Cancel</button>` : ''}
            </div>
        </div>
    `).join('');
}

let _qrExpiryTimer = null;
function closePaymentModal() {
    clearInterval(_qrExpiryTimer);
    document.getElementById('paymentModal').style.display = 'none';
}

function copyText(val, label) {
    navigator.clipboard?.writeText(val).then(() => showToast(`${label} copied!`)).catch(() => prompt(`Copy ${label}:`, val));
}

async function openUpiQrPayment(orderId) {
    const { ok, data } = await apiFetch('/payments/upi-direct', {
        method: 'POST',
        body: JSON.stringify({ order_id: orderId, thread_id: currentThreadId }),
    });
    if (!ok) {
        showToast(data.detail || 'Could not generate UPI QR', true);
        return;
    }
    const p = data.payment;
    const links = data.app_links || {};
    const vpa = p.vpa || 'mohammadali8587@sbi';
    const payee = p.payee_name || 'AZHAR ALI';

    document.getElementById('payModalTitle').innerHTML = `<i class="fa-solid fa-qrcode"></i> Pay Order #${orderId} — ${money(p.amount)}`;
    document.getElementById('payModalBody').innerHTML = `
        <div style="font-size:0.84rem;color:var(--text-muted);">Scan with <strong>GPay, PhonePe, Paytm, BHIM</strong> or any UPI app</div>
        <div class="qr-box">
            <img src="${escapeHtml(data.qr_url)}?t=${Date.now()}" alt="Dynamic UPI QR Code">
        </div>
        <div><strong>${escapeHtml(payee)}</strong></div>
        <div class="upi-id-pill">
            <code>${escapeHtml(vpa)}</code>
            <button class="btn btn-small" onclick="copyText('${escapeHtml(vpa)}', 'UPI ID')"><i class="fa-regular fa-copy"></i></button>
        </div>
        <div style="font-size:0.76rem;color:var(--text-muted);">Ref: <code>${escapeHtml(p.transaction_ref)}</code> • Expires in: <strong id="qrTimer">--:--</strong></div>
        <div class="upi-apps-row">
            <a class="btn btn-primary btn-small" href="${escapeHtml(links.gpay || links.upi)}">Google Pay</a>
            <a class="btn btn-primary btn-small" href="${escapeHtml(links.phonepe || links.upi)}">PhonePe</a>
            <a class="btn btn-primary btn-small" href="${escapeHtml(links.paytm || links.upi)}">Paytm</a>
            <a class="btn btn-success btn-small" href="${escapeHtml(links.upi || '#')}">Any UPI / BHIM</a>
        </div>
        <div class="pay-warning">
            <i class="fa-solid fa-shield-halved"></i> <strong>Important:</strong> Screenshots or claims are NOT accepted as proof. After paying exact <strong>${money(p.amount)}</strong>, enter your 12-digit UTR below. Order marks <strong>PAID</strong> once our manager verifies the credit in the bank account.
        </div>
        <div style="display:flex;gap:6px;margin-top:8px;">
            <input type="text" id="utrInput" class="note-input" placeholder="Enter 12-digit UPI UTR / Ref No.">
            <button class="btn btn-success btn-small" onclick="submitUtr(${p.payment_id})">Submit UTR</button>
        </div>
        <button class="btn btn-small" style="width:100%;margin-top:8px;" onclick="selectCashAtCounter(${orderId})"><i class="fa-solid fa-money-bill-wave"></i> Prefer Cash? Pay at Counter</button>
    `;
    document.getElementById('paymentModal').style.display = 'flex';
    refreshCustomerOrders();

    // Live expiry countdown
    clearInterval(_qrExpiryTimer);
    if (p.expires_at) {
        const expMs = new Date(p.expires_at).getTime();
        const tick = () => {
            const left = Math.max(0, Math.floor((expMs - Date.now()) / 1000));
            const el = document.getElementById('qrTimer');
            if (!el) return clearInterval(_qrExpiryTimer);
            const m = String(Math.floor(left / 60)).padStart(2, '0');
            const s = String(left % 60).padStart(2, '0');
            el.textContent = left > 0 ? `${m}:${s}` : 'EXPIRED';
            if (left === 0) clearInterval(_qrExpiryTimer);
        };
        tick();
        _qrExpiryTimer = setInterval(tick, 1000);
    }
}

async function submitUtr(paymentId) {
    const utr = (document.getElementById('utrInput')?.value || '').trim();
    if (!utr) return showToast('Enter your 12-digit UTR number.', true);
    const { ok, data } = await apiFetch('/payments/upi-utr', {
        method: 'POST',
        body: JSON.stringify({ payment_id: paymentId, utr_ref: utr, thread_id: currentThreadId }),
    });
    showToast(data.message || data.detail, !ok);
    if (ok) {
        closePaymentModal();
        refreshCustomerOrders();
        if (currentUser) loadPayments();
    }
}

async function selectCashAtCounter(orderId) {
    const { ok, data } = await apiFetch('/payments/cash', {
        method: 'POST',
        body: JSON.stringify({ order_id: orderId, thread_id: currentThreadId }),
    });
    if (!ok) return showToast(data.detail || 'Could not select cash', true);
    const p = data.payment;
    document.getElementById('payModalTitle').innerHTML = `<i class="fa-solid fa-money-bill-wave"></i> Pay Cash at Counter`;
    document.getElementById('payModalBody').innerHTML = `
        <div class="cash-box">
            <strong>Order #${orderId}</strong> — Amount Due: <strong>${money(p.amount)}</strong><br>
            Reference: <code>${escapeHtml(p.transaction_ref)}</code><br><br>
            Please visit the <strong>AAS Restaurant Counter</strong>, share your Order ID <strong>#${orderId}</strong>, and pay <strong>${money(p.amount)}</strong> in cash.<br><br>
            <em>Status stays <strong>CASH_DUE_AT_COUNTER</strong> until our staff collects and confirms your payment.</em>
        </div>
        <button class="btn btn-primary" style="width:100%;" onclick="closePaymentModal()">Got It</button>
    `;
    document.getElementById('paymentModal').style.display = 'flex';
    refreshCustomerOrders();
    if (currentUser) loadPayments();
}

async function customerCancel(orderId) {
    if (!confirm(`Cancel Order #${orderId}?`)) return;
    const { ok, data } = await apiFetch('/cancel', {
        method: 'POST',
        body: JSON.stringify({ order_id: orderId, thread_id: currentThreadId, reason: 'Customer cancelled via UI' }),
    });
    showToast(data.message || data.detail || 'Done', !ok);
    refreshCustomerOrders();
    refreshMenu();
    if (currentUser) refreshAllStaffViews();
}

// ==================== MENU & INVENTORY ====================
async function refreshMenu() {
    const tbody = document.getElementById('inventoryBody');
    const { ok, data } = await apiFetch('/menu?include_inactive=true');
    if (!ok) return;
    const isMgr = currentUser && ['MANAGER', 'ADMIN'].includes(currentUser.role);
    tbody.innerHTML = (data.menu || []).map(item => {
        const stockBadge = item.is_quarantined
            ? '<span class="badge badge-danger">QUARANTINED</span>'
            : (item.available_qty > item.reorder_level
                ? `<span class="badge badge-ok">${item.available_qty} In Stock</span>`
                : (item.available_qty > 0 ? `<span class="badge badge-warn">${item.available_qty} Low</span>` : '<span class="badge badge-danger">Out</span>'));
        const actions = isMgr
            ? `<button class="btn btn-small ${item.is_quarantined ? 'btn-success' : 'btn-danger'}" onclick="toggleQuarantine(${item.item_id}, ${!item.is_quarantined})">${item.is_quarantined ? 'Release' : 'Quarantine'}</button>
               <button class="btn btn-small btn-warning" onclick="recordWastePrompt(${item.item_id}, '${escapeHtml(item.name).replace(/'/g, '')}')">Waste</button>`
            : '<span style="color:var(--text-muted);font-size:0.72rem;">View</span>';
        return `
            <tr>
                <td><strong>${escapeHtml(item.name)}</strong><div style="font-size:0.7rem;color:var(--text-muted);">${escapeHtml(item.description || '')}</div></td>
                <td>${escapeHtml(item.category || 'Main')}</td>
                <td>${money(item.price)}<div style="font-size:0.68rem;color:var(--text-muted);">Cost: ${money(item.cost_price || 0)}</div></td>
                <td>${stockBadge}</td>
                <td>${item.is_active ? 'Active' : 'Inactive'}</td>
                <td>${actions}</td>
            </tr>
        `;
    }).join('');

    if (currentUser) {
        const tx = await apiFetch('/inventory/transactions?limit=25');
        const list = document.getElementById('inventoryTxList');
        if (tx.ok && list) {
            list.innerHTML = (tx.data.transactions || []).map(t => `
                <div class="compact-row">
                    <span><strong>${escapeHtml(t.tx_type)}</strong> • ${escapeHtml(t.item_name)} (${t.change_qty >= 0 ? '+' : ''}${t.change_qty} → ${t.balance_after})</span>
                    <span style="color:var(--text-muted);">${escapeHtml(t.reason || '')} • ${escapeHtml(t.actor)}</span>
                </div>
            `).join('') || '<div class="empty-state">No inventory movements yet.</div>';
        }
    }
}

async function addMenuItemUI() {
    const body = {
        name: document.getElementById('newItemName').value.trim(),
        category: document.getElementById('newItemCat').value.trim() || 'Main',
        price: Number(document.getElementById('newItemPrice').value),
        cost_price: Number(document.getElementById('newItemCost').value || 0),
        available_qty: Number(document.getElementById('newItemQty').value || 0),
    };
    const { ok, data } = await apiFetch('/menu', { method: 'POST', body: JSON.stringify(body) });
    showToast(data.message || data.detail || 'Done', !ok);
    if (ok) {
        document.getElementById('newItemName').value = '';
        refreshMenu();
    }
}

async function toggleQuarantine(itemId, q) {
    const reason = prompt(`Reason to ${q ? 'quarantine (stop serving)' : 'release'} item #${itemId}?`, q ? 'Food safety inspection' : 'Inspection cleared');
    if (!reason) return;
    const { ok, data } = await apiFetch(`/menu/${itemId}/quarantine`, { method: 'POST', body: JSON.stringify({ quarantined: q, reason }) });
    showToast(data.message || data.detail, !ok);
    refreshMenu();
}

async function recordWastePrompt(itemId, name) {
    const qty = Number(prompt(`Waste quantity for ${name}?`, '1'));
    if (!qty || qty <= 0) return;
    const reason = prompt('Reason (spoiled/burnt/dropped)?', 'Spoiled');
    if (!reason) return;
    const { ok, data } = await apiFetch('/inventory/waste', { method: 'POST', body: JSON.stringify({ item_id: itemId, qty, reason, deduct_from_stock: true }) });
    showToast(data.message || data.detail, !ok);
    refreshMenu();
}

// ==================== ANALYTICS ====================
async function loadAnalytics() {
    const el = document.getElementById('analyticsContainer');
    const { ok, data } = await apiFetch('/analytics');
    if (!ok) {
        el.innerHTML = `<div class="empty-state">${escapeHtml(data.detail || 'Manager/Admin login required.')}</div>`;
        return;
    }
    el.innerHTML = `
        <div class="metric-card"><div class="metric-label">Today Revenue</div><div class="metric-value green">${money(data.today_revenue)}</div></div>
        <div class="metric-card"><div class="metric-label">Net Verified Revenue</div><div class="metric-value green">${money(data.net_revenue)}</div></div>
        <div class="metric-card"><div class="metric-label">Est. Gross Profit</div><div class="metric-value green">${money(data.estimated_profit)}</div></div>
        <div class="metric-card"><div class="metric-label">Tax Collected</div><div class="metric-value">${money(data.tax_collected)}</div></div>
        <div class="metric-card"><div class="metric-label">Refunds</div><div class="metric-value red">${money(data.refund_amount)}</div></div>
        <div class="metric-card"><div class="metric-label">Outstanding Unpaid</div><div class="metric-value amber">${money(data.outstanding_payment_amount)}</div></div>
        <div class="metric-card"><div class="metric-label">Food Cost %</div><div class="metric-value">${data.food_cost_percent}%</div></div>
        <div class="metric-card"><div class="metric-label">Paid Orders</div><div class="metric-value">${data.paid_orders}</div></div>
        <div class="metric-card"><div class="metric-label">Pending Orders</div><div class="metric-value amber">${data.pending_orders}</div></div>
        <div class="metric-card"><div class="metric-label">Cancelled Orders</div><div class="metric-value red">${data.cancelled_orders}</div></div>
        <div class="metric-card"><div class="metric-label">Food Waste Units</div><div class="metric-value amber">${data.food_waste_units}</div></div>
        <div class="metric-card"><div class="metric-label">Open Safety Incidents</div><div class="metric-value ${data.open_food_safety_incidents > 0 ? 'red' : 'green'}">${data.open_food_safety_incidents}</div></div>
    `;
    if (data.suspicious_alerts && data.suspicious_alerts.length) {
        el.innerHTML += `<div style="grid-column:1/-1;" class="op-card critical"><strong>🚨 Alerts</strong>${data.suspicious_alerts.map(a => `<div>${statusBadge(a.severity)} ${escapeHtml(a.message)}</div>`).join('')}</div>`;
    }
    if (data.best_sellers && data.best_sellers.length) {
        el.innerHTML += `<div style="grid-column:1/-1;" class="op-card"><strong>🏆 Best Sellers</strong>${data.best_sellers.map(b => `<div class="compact-row"><span>${escapeHtml(b.item_name)}</span><span>${b.total_qty} sold (${money(b.sales)})</span></div>`).join('')}</div>`;
    }
}

// ==================== APPROVALS (HITL) ====================
async function loadApprovals() {
    const queue = document.getElementById('hitlQueue');
    const hist = document.getElementById('allApprovalsList');
    const badge = document.getElementById('tabPendingBadge');
    const [ordRes, appRes] = await Promise.all([apiFetch('/orders'), apiFetch('/approvals?status=ALL')]);
    if (!ordRes.ok || !appRes.ok) {
        queue.innerHTML = `<div class="empty-state">${escapeHtml((appRes.data && appRes.data.detail) || 'Manager/Admin login required.')}</div>`;
        return;
    }

    const pendingOrders = (ordRes.data.orders || []).filter(o => o.status === 'PENDING_APPROVAL');
    const nonOrderApprovals = (appRes.data.approvals || []).filter(a => a.status === 'PENDING' && a.action_type !== 'ORDER_APPROVAL');
    badge.textContent = pendingOrders.length + nonOrderApprovals.length;

    let html = '';
    pendingOrders.forEach(o => {
        const itemsHtml = o.items.map(i => `
            <label style="display:flex;align-items:center;gap:6px;font-size:0.82rem;">
                <input type="checkbox" class="hitl-check-${o.order_id}" value="${escapeHtml(i.name)}" checked>
                ${escapeHtml(i.name)} x${i.qty}
            </label>
        `).join('');
        html += `
            <div class="op-card pending">
                <div class="op-card-header">
                    <strong>Order #${o.order_id} • ${money(o.final_total)} (${escapeHtml(o.order_type)}${o.table_number ? ` ${escapeHtml(o.table_number)}` : ''})</strong>
                    ${statusBadge('PENDING_APPROVAL')}
                </div>
                <div style="font-size:0.78rem;color:var(--text-muted);">Session: ${escapeHtml(o.customer_thread_id)} | Subtotal: ${money(o.subtotal)} + Tax: ${money(o.tax_amount)}</div>
                ${itemsHtml}
                <input class="note-input" id="note-${o.order_id}" placeholder="Manager remarks...">
                <div class="op-actions">
                    <button class="btn btn-danger btn-small" onclick="decideOrder(${o.order_id}, 'reject')">Reject All</button>
                    <button class="btn btn-success btn-small" onclick="approveOrderWithSelection(${o.order_id})">Approve Selected</button>
                </div>
            </div>
        `;
    });

    nonOrderApprovals.forEach(a => {
        html += `
            <div class="op-card ${a.risk_level === 'CRITICAL' ? 'critical' : 'pending'}">
                <div class="op-card-header">
                    <strong>#${a.approval_id} ${escapeHtml(a.action_type)} (${escapeHtml(a.entity_type)} #${a.entity_id})</strong>
                    ${statusBadge(a.risk_level)}
                </div>
                <div style="font-size:0.8rem;">${escapeHtml(a.reason)}</div>
                <div style="font-size:0.76rem;color:var(--info);">AI Recommendation: ${escapeHtml(a.ai_recommendation)}</div>
                <input class="note-input" id="gen-note-${a.approval_id}" placeholder="Manager remarks...">
                <div class="op-actions">
                    <button class="btn btn-danger btn-small" onclick="decideGeneric(${a.approval_id}, 'reject')">Reject</button>
                    <button class="btn btn-success btn-small" onclick="decideGeneric(${a.approval_id}, 'approve')">Approve</button>
                </div>
            </div>
        `;
    });

    queue.innerHTML = html || '<div class="empty-state">No pending manager approvals.</div>';
    hist.innerHTML = (appRes.data.approvals || []).slice(0, 20).map(a => `
        <div class="compact-row">
            <span><strong>#${a.approval_id}</strong> ${escapeHtml(a.action_type)} (${escapeHtml(a.entity_type)} #${a.entity_id})</span>
            <span>${statusBadge(a.status)} ${escapeHtml(a.decided_by || '')}</span>
        </div>
    `).join('');
}

async function approveOrderWithSelection(orderId) {
    const boxes = document.querySelectorAll(`.hitl-check-${orderId}`);
    const checked = [];
    boxes.forEach(b => { if (b.checked) checked.push(b.value); });
    if (checked.length === 0) return showToast('Select at least 1 item or click Reject All', true);
    const note = (document.getElementById(`note-${orderId}`)?.value || '').trim();
    const url = checked.length === boxes.length ? '/approve' : '/partial-approve';
    const body = checked.length === boxes.length
        ? { order_id: orderId, decision: 'approve', note }
        : { order_id: orderId, approved_items: checked, note };
    const { ok, data } = await apiFetch(url, { method: 'POST', body: JSON.stringify(body) });
    showToast(ok ? `Order #${orderId} approved!` : (data.detail || 'Approval failed'), !ok);
    refreshAllStaffViews();
    refreshCustomerOrders();
}

async function decideOrder(orderId, decision) {
    const note = (document.getElementById(`note-${orderId}`)?.value || '').trim();
    const { ok, data } = await apiFetch('/approve', { method: 'POST', body: JSON.stringify({ order_id: orderId, decision, note }) });
    showToast(ok ? `Order #${orderId} ${decision}ed` : (data.detail || 'Failed'), !ok);
    refreshAllStaffViews();
    refreshCustomerOrders();
}

async function decideGeneric(approvalId, decision) {
    const remarks = (document.getElementById(`gen-note-${approvalId}`)?.value || '').trim();
    const { ok, data } = await apiFetch(`/approvals/${approvalId}/decide`, { method: 'POST', body: JSON.stringify({ decision, remarks }) });
    showToast(data.message || data.detail, !ok);
    refreshAllStaffViews();
}

// ==================== ORDERS & KDS ====================
async function refreshOrders() {
    const el = document.getElementById('ordersList');
    const { ok, data } = await apiFetch('/orders');
    if (!ok) {
        el.innerHTML = `<div class="empty-state">${escapeHtml(data.detail || 'Staff login required.')}</div>`;
        return;
    }
    el.innerHTML = (data.orders || []).map(o => `
        <div class="op-card">
            <div class="op-card-header">
                <strong>Order #${o.order_id} • ${money(o.final_total)} ${o.table_number ? `(Table ${escapeHtml(o.table_number)})` : `(${escapeHtml(o.order_type)})`}</strong>
                <div>${statusBadge(o.status)} ${statusBadge(o.payment_status)}</div>
            </div>
            <div style="font-size:0.8rem;">${o.items.map(i => `${escapeHtml(i.name)} x${i.qty}`).join(', ')}</div>
            <div style="font-size:0.72rem;color:var(--text-muted);">Session: ${escapeHtml(o.customer_thread_id)} | Subtotal: ${money(o.subtotal)} | Tax: ${money(o.tax_amount)} | Disc: ${money(o.discount_amount)}${o.delay_minutes ? ` | Est Delay: ${o.delay_minutes}m` : ''}</div>
            ${o.manager_note ? `<div style="font-size:0.75rem;color:var(--warning);">Note: ${escapeHtml(o.manager_note)}</div>` : ''}
            <div class="op-actions">
                ${['APPROVED', 'READY'].includes(o.status) ? `<button class="btn btn-success btn-small" onclick="kitchenMove(${o.order_id}, 'DELIVERED')">Mark Delivered</button>` : ''}
                ${['PENDING_APPROVAL', 'APPROVED', 'ACCEPTED', 'PREPARING', 'READY', 'CANCEL_REQUESTED'].includes(o.status) ? `<button class="btn btn-danger btn-small" onclick="staffCancel(${o.order_id})">Cancel</button>` : ''}
            </div>
        </div>
    `).join('') || '<div class="empty-state">No orders yet.</div>';
}

async function staffCancel(orderId) {
    const reason = prompt(`Reason to cancel Order #${orderId}?`, 'Manager cancelled');
    if (reason === null) return;
    const { ok, data } = await apiFetch('/cancel', { method: 'POST', body: JSON.stringify({ order_id: orderId, reason }) });
    showToast(data.message || data.detail, !ok);
    refreshAllStaffViews();
    refreshCustomerOrders();
}

async function loadKitchen() {
    const el = document.getElementById('kitchenOrdersList');
    const ingEl = document.getElementById('ingredientsList');
    const [kRes, iRes] = await Promise.all([apiFetch('/kitchen/orders'), apiFetch('/ingredients')]);
    if (!kRes.ok) {
        el.innerHTML = `<div class="empty-state">${escapeHtml(kRes.data.detail || 'Kitchen login required.')}</div>`;
        return;
    }
    el.innerHTML = (kRes.data.orders || []).map(o => `
        <div class="op-card">
            <div class="op-card-header">
                <strong>Order #${o.order_id} (${escapeHtml(o.order_type)}${o.table_number ? ` ${escapeHtml(o.table_number)}` : ''})</strong>
                ${statusBadge(o.status)}
            </div>
            <div style="font-size:0.84rem;">${o.items.map(i => `${escapeHtml(i.name)} <strong>x${i.qty}</strong>`).join(' • ')}</div>
            <div class="op-actions">
                ${['APPROVED', 'CONFIRMED'].includes(o.status) ? `<button class="btn btn-info btn-small" onclick="kitchenMove(${o.order_id}, 'ACCEPTED')">Accept</button>` : ''}
                ${['APPROVED', 'CONFIRMED', 'ACCEPTED'].includes(o.status) ? `<button class="btn btn-warning btn-small" onclick="kitchenMove(${o.order_id}, 'PREPARING')">Start Cooking</button>` : ''}
                ${o.status === 'PREPARING' ? `<button class="btn btn-success btn-small" onclick="kitchenMove(${o.order_id}, 'READY')">Mark Ready</button>` : ''}
                ${o.status === 'READY' ? `<button class="btn btn-success btn-small" onclick="kitchenMove(${o.order_id}, 'SERVED')">Mark Served</button>` : ''}
                ${['SERVED', 'DELIVERED'].includes(o.status) ? `<button class="btn btn-primary btn-small" onclick="kitchenMove(${o.order_id}, 'COMPLETED')">Complete</button>` : ''}
                <button class="btn btn-small" onclick="reportDelay(${o.order_id})">Delay</button>
            </div>
        </div>
    `).join('') || '<div class="empty-state">Kitchen queue is clear.</div>';

    if (iRes.ok) {
        ingEl.innerHTML = (iRes.data.ingredients || []).map(ing => `
            <div class="compact-row">
                <span>${escapeHtml(ing.name)} (${ing.qty_on_hand} ${escapeHtml(ing.unit)})</span>
                <button class="btn btn-small ${ing.is_available ? 'btn-danger' : 'btn-success'}" onclick="toggleIng(${ing.ingredient_id}, ${!ing.is_available})">${ing.is_available ? 'Mark Out' : 'Mark Available'}</button>
            </div>
        `).join('');
    }
}

async function kitchenMove(orderId, status) {
    const { ok, data } = await apiFetch(`/kitchen/orders/${orderId}/status`, { method: 'POST', body: JSON.stringify({ status }) });
    showToast(data.message || data.detail, !ok);
    refreshAllStaffViews();
    refreshCustomerOrders();
}

async function reportDelay(orderId) {
    const mins = Number(prompt('Estimated delay (minutes)?', '15'));
    if (!mins) return;
    const reason = prompt('Reason?', 'High kitchen volume') || 'High volume';
    const { ok, data } = await apiFetch(`/kitchen/orders/${orderId}/delay`, { method: 'POST', body: JSON.stringify({ delay_minutes: mins, reason }) });
    showToast(data.message || data.detail, !ok);
    loadKitchen();
}

async function toggleIng(id, avail) {
    const reason = avail ? '' : (prompt('Reason unavailable?', 'Out of stock') || 'Out of stock');
    const { ok, data } = await apiFetch(`/ingredients/${id}/availability`, { method: 'POST', body: JSON.stringify({ is_available: avail, reason }) });
    showToast(data.message || data.detail, !ok);
    loadKitchen();
}

// ==================== COMPLAINTS & FOOD SAFETY ====================
async function loadComplaints() {
    const incEl = document.getElementById('foodSafetyList');
    const compEl = document.getElementById('complaintsList');
    const [cRes, iRes] = await Promise.all([apiFetch('/complaints'), apiFetch('/food-safety-incidents')]);
    if (!cRes.ok) {
        compEl.innerHTML = `<div class="empty-state">${escapeHtml(cRes.data.detail || 'Manager/Admin login required.')}</div>`;
        return;
    }
    incEl.innerHTML = (iRes.data.incidents || []).map(inc => `
        <div class="op-card critical">
            <div class="op-card-header">
                <strong>🚨 Incident #${inc.incident_id}: ${escapeHtml(inc.incident_type)} — ${escapeHtml(inc.item_name)} (x${inc.affected_qty})</strong>
                ${statusBadge(inc.status)}
            </div>
            <div style="font-size:0.78rem;">Order #${inc.order_id || 'N/A'} • Quarantined: <strong>${inc.batch_quarantined ? 'YES' : 'NO'}</strong> • ${escapeHtml(inc.action_taken)}</div>
        </div>
    `).join('');

    compEl.innerHTML = (cRes.data.complaints || []).map(c => `
        <div class="op-card ${c.severity === 'CRITICAL' ? 'critical' : ''}">
            <div class="op-card-header">
                <strong>Complaint #${c.complaint_id} (Order #${c.order_id || 'N/A'}) • ${escapeHtml(c.category)}</strong>
                <div>${statusBadge(c.severity)} ${statusBadge(c.status)}</div>
            </div>
            <div style="font-size:0.8rem;">${escapeHtml(c.description)}</div>
            <div style="font-size:0.74rem;color:var(--text-muted);">Affected: ${escapeHtml(c.affected_item || 'Unspecified')} x${c.affected_qty} (${money(c.affected_amount)}) | Session: ${escapeHtml(c.thread_id)}</div>
            ${c.status !== 'RESOLVED' && c.status !== 'CLOSED_REJECTED' ? `
                <div class="op-actions">
                    <button class="btn btn-warning btn-small" onclick="resolveComp(${c.complaint_id}, 'REPLACEMENT')">Replacement</button>
                    <button class="btn btn-success btn-small" onclick="resolveComp(${c.complaint_id}, 'PARTIAL_REFUND')">Partial Refund</button>
                    <button class="btn btn-danger btn-small" onclick="resolveComp(${c.complaint_id}, 'FULL_REFUND')">Full Refund</button>
                    <button class="btn btn-small" onclick="resolveComp(${c.complaint_id}, 'REJECT')">Reject</button>
                </div>
            ` : `<div style="font-size:0.74rem;color:var(--success);">Resolved: ${escapeHtml(c.manager_decision)} by ${escapeHtml(c.resolved_by || '')}</div>`}
        </div>
    `).join('') || '<div class="empty-state">No complaints filed.</div>';
}

async function resolveComp(id, decision) {
    const note = prompt(`Resolution note for Complaint #${id} (${decision}):`, `${decision} approved after review`);
    if (note === null) return;
    const { ok, data } = await apiFetch(`/complaints/${id}/resolve`, { method: 'POST', body: JSON.stringify({ decision, resolution_note: note }) });
    showToast(data.message || data.detail, !ok);
    loadComplaints();
    loadPayments();
    loadApprovals();
}

// ==================== PAYMENTS & REFUNDS ====================
async function loadPayments() {
    const rEl = document.getElementById('refundsList');
    const pEl = document.getElementById('paymentsList');
    const [pRes, rRes] = await Promise.all([apiFetch('/payments'), apiFetch('/refunds')]);
    if (!pRes.ok) {
        pEl.innerHTML = `<div class="empty-state">${escapeHtml(pRes.data.detail || 'Manager/Admin login required.')}</div>`;
        return;
    }
    rEl.innerHTML = (rRes.data.refunds || []).map(r => `
        <div class="op-card ${r.status === 'REFUND_PENDING' ? 'pending' : ''}">
            <div class="op-card-header">
                <strong>Refund #${r.refund_id} (Order #${r.order_id}) — ${money(r.amount)}</strong>
                ${statusBadge(r.status)}
            </div>
            <div style="font-size:0.78rem;">${escapeHtml(r.reason)}</div>
            ${r.status === 'REFUND_PENDING' ? `
                <div class="op-actions">
                    <button class="btn btn-danger btn-small" onclick="decideRefund(${r.refund_id}, 'reject')">Reject</button>
                    <button class="btn btn-success btn-small" onclick="decideRefund(${r.refund_id}, 'approve')">Approve (Sandbox)</button>
                </div>
            ` : `<div style="font-size:0.72rem;color:var(--text-muted);">Ref: ${escapeHtml(r.transaction_ref || r.failure_reason || '')}</div>`}
        </div>
    `).join('');

    pEl.innerHTML = (pRes.data.payments || []).map(p => {
        const isPendingVerify = ['PAYMENT_PENDING', 'CASH_DUE_AT_COUNTER', 'PAYMENT_EXPIRED'].includes(p.status);
        const btnLabel = p.provider === 'CASH_COUNTER' ? 'Cash Collected' : 'Verify & Mark Paid';
        const utrHtml = p.utr_ref ? ` • UTR: <code>${escapeHtml(p.utr_ref)}</code>` : '';
        return `
        <div class="compact-row">
            <span>
                <strong>${escapeHtml(p.transaction_ref)}</strong> • Order #${p.order_id} • <strong>${money(p.amount)}</strong> (${escapeHtml(p.provider)})${utrHtml}
                ${p.verified_by ? `<div style="font-size:0.68rem;color:var(--success);">Verified by ${escapeHtml(p.verified_by)}</div>` : ''}
            </span>
            <span style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
                ${statusBadge(p.status)}
                ${isPendingVerify ? `<button class="btn btn-success btn-small" onclick="reconcilePay(${p.payment_id}, 'PAID', '${escapeHtml(p.utr_ref || '')}')">${btnLabel}</button>` : ''}
                ${isPendingVerify ? `<button class="btn btn-danger btn-small" onclick="reconcilePay(${p.payment_id}, 'PAYMENT_FAILED', '')">Failed</button>` : ''}
            </span>
        </div>
    `;
    }).join('') || '<div class="empty-state">No payments yet.</div>';
}

async function decideRefund(id, decision) {
    const { ok, data } = await apiFetch(`/refunds/${id}/decide`, { method: 'POST', body: JSON.stringify({ decision, remarks: `${decision}d via dashboard` }) });
    showToast(data.message || data.detail, !ok);
    loadPayments();
    loadAnalytics();
}

async function reconcilePay(id, finalStatus, existingUtr = '') {
    let utr = existingUtr;
    if (finalStatus === 'PAID') {
        const confirmed = confirm(`ONLY confirm if you ACTUALLY received this money in your SBI bank/UPI app or cash counter!\n\nMark Payment #${id} as PAID?`);
        if (!confirmed) return;
    }
    const { ok, data } = await apiFetch(`/payments/${id}/reconcile`, { method: 'POST', body: JSON.stringify({ final_status: finalStatus, utr_ref: utr || null }) });
    showToast(data.message || data.detail, !ok);
    loadPayments();
    loadAnalytics();
    refreshCustomerOrders();
}

// ==================== TABLES ====================
async function loadTables() {
    const el = document.getElementById('tablesGrid');
    const { ok, data } = await apiFetch('/tables');
    if (!ok) return;
    const isStaff = currentUser && ['STAFF', 'MANAGER', 'ADMIN'].includes(currentUser.role);
    el.innerHTML = (data.tables || []).map(t => `
        <div class="table-tile ${t.status.toLowerCase()}">
            <strong>${escapeHtml(t.table_number)}</strong>
            <div style="font-size:0.74rem;color:var(--text-muted);">${t.capacity} seats</div>
            <div>${statusBadge(t.status)}</div>
            ${t.current_order_id ? `<div style="font-size:0.74rem;">Order #${t.current_order_id}</div>` : ''}
            ${isStaff && t.status !== 'AVAILABLE' ? `<button class="btn btn-small" onclick="releaseTable('${escapeHtml(t.table_number)}')">Release</button>` : ''}
        </div>
    `).join('');
}

async function releaseTable(tnum) {
    const { ok, data } = await apiFetch(`/tables/${encodeURIComponent(tnum)}/release`, { method: 'POST' });
    showToast(data.message || data.detail, !ok);
    loadTables();
}

// ==================== ADMIN & DIAGRAM ====================
async function renderDiagram() {
    const el = document.getElementById('mermaidDiagram');
    if (!window.mermaid) return;
    const { ok, data } = await apiFetch('/diagram');
    if (!ok || !data.mermaid) return;
    try {
        el.removeAttribute('data-processed');
        el.textContent = data.mermaid;
        await mermaid.run({ nodes: [el] });
    } catch (e) {
        el.innerHTML = '<span style="color:var(--danger);">Diagram render failed.</span>';
    }
}

async function loadAdminData() {
    const [cRes, sRes, aRes] = await Promise.all([apiFetch('/customers'), apiFetch('/settings'), apiFetch('/audit-logs?limit=40')]);
    document.getElementById('customersList').innerHTML = cRes.ok
        ? (cRes.data.customers || []).map(c => `<div class="compact-row"><span><strong>${escapeHtml(c.name)}</strong> (${escapeHtml(c.external_ref)})</span><span>${c.order_count} orders • ${money(c.total_spent)}</span></div>`).join('') || '<div class="empty-state">No customers yet.</div>'
        : '<div class="empty-state">Manager/Admin login required.</div>';

    document.getElementById('settingsList').innerHTML = sRes.ok
        ? Object.entries(sRes.data.settings || {}).map(([k, v]) => `<div class="compact-row"><span><code>${escapeHtml(k)}</code></span><span><strong>${escapeHtml(String(v))}</strong></span></div>`).join('')
        : '<div class="empty-state">Manager/Admin login required.</div>';

    document.getElementById('auditLogsList').innerHTML = aRes.ok
        ? (aRes.data.logs || []).map(l => `<div class="compact-row"><span><strong>${escapeHtml(l.action)}</strong> • ${escapeHtml(l.entity_type)}#${escapeHtml(l.entity_id)}</span><span style="color:var(--text-muted);">${escapeHtml(l.actor)} (${escapeHtml(l.actor_role)})</span></div>`).join('') || '<div class="empty-state">No audit logs yet.</div>'
        : '<div class="empty-state">Manager/Admin login required.</div>';
}

async function resetSystem() {
    if (!confirm('ADMIN ONLY: Reset database AND persistent LangGraph conversation memory?')) return;
    const { ok, data } = await apiFetch('/reset', { method: 'POST' });
    showToast(data.message || data.detail, !ok);
    if (ok) {
        loadThreadHistory(currentThreadId);
        refreshCustomerOrders();
        refreshAllStaffViews();
    }
}
