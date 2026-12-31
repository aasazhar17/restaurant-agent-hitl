// static/app.js — AAS Restaurant Commercial SaaS UI (All Backend APIs Preserved, Zero Mock Data)

let currentThreadId = 'cust_session_1';
let currentView = 'chat';
let authToken = localStorage.getItem('aas_staff_token') || null;
let currentUser = null;
let isSending = false;
let cachedMenu = [];
let cachedOrders = [];
let selectedMenuCat = 'ALL';
let selectedOrderFilter = 'ALL';
let _qrExpiryTimer = null;
let lastHistoryCount = -1;
let lastHistoryThread = '';

const VIEW_META = {
    chat: { title: 'AI Ordering Assistant', sub: 'Natural language ordering in English, Hindi & Hinglish with HITL approval' },
    menu: { title: 'Live Menu', sub: 'Real-time dishes, prices, descriptions & stock availability' },
    overview: { title: 'Overview & P&L Analytics', sub: 'Verified revenue, taxes, food cost %, waste & suspicious alerts' },
    approvals: { title: 'Manager HITL Approvals', sub: 'Human-in-the-loop queue for orders, refunds, complaints & stock adjustments' },
    orders: { title: 'Live Orders Tracker', sub: 'Full 12-state order lifecycle with tax, discounts & table assignment' },
    kitchen: { title: 'Kitchen Display System (KDS)', sub: 'Real-time prep board, delay reporting & ingredient availability' },
    tables: { title: 'Floor & Table Management', sub: 'Live seating availability, dine-in assignments & table release' },
    payments: { title: 'Payments, UPI QR & Refunds', sub: 'Dynamic UPI QR to mohammadali8587@sbi, Cash at Counter & Razorpay ready' },
    complaints: { title: 'Food Safety & Complaints', sub: 'Critical incident tracking, batch quarantine & exact-item ₹ scoping' },
    inventory: { title: 'Inventory & Menu Admin', sub: 'Stock levels, waste tracking, quarantine controls & transaction ledger' },
    admin: { title: 'Admin Console & LangGraph', sub: 'Workflow visualizer, customers, system settings & immutable audit logs' },
};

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
    html = html.replace(/```([\s\S]*?)```/g, '<pre style="white-space:pre-wrap;background:rgba(0,0,0,0.3);padding:8px;border-radius:7px;margin:5px 0;"><code>$1</code></pre>');
    html = html.replace(/`([^`\n]+)`/g, '<code>$1</code>');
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

function dishEmoji(name, cat) {
    const n = String(name || '').toLowerCase();
    const c = String(cat || '').toLowerCase();
    if (n.includes('biryani') || c.includes('biryani') || n.includes('pulao') || n.includes('rice')) return '🍛';
    if (n.includes('pizza') || c.includes('pizza')) return '🍕';
    if (n.includes('burger') || c.includes('burger')) return '🍔';
    if (n.includes('fries') || c.includes('side')) return '🍟';
    if (n.includes('mango') || n.includes('shake')) return '🥭';
    if (n.includes('coffee') || n.includes('chai') || n.includes('tea')) return '☕';
    if (n.includes('pasta') || n.includes('noodle') || n.includes('maggie')) return '🍝';
    if (n.includes('sandwich') || n.includes('roll') || n.includes('wrap')) return '🥪';
    if (n.includes('cake') || n.includes('dessert') || n.includes('ice')) return '🍰';
    if (n.includes('cola') || n.includes('coke') || c.includes('bev') || n.includes('drink')) return '🥤';
    return '🍽️';
}

function catClass(cat) {
    const c = String(cat || '').toLowerCase();
    if (c.includes('pizza')) return 'cat-pizza';
    if (c.includes('burger')) return 'cat-burger';
    if (c.includes('bev')) return 'cat-beverage';
    return '';
}

function showToast(msg, isErr = false) {
    const el = document.getElementById('toast');
    el.textContent = msg;
    el.style.borderColor = isErr ? 'rgba(244,63,94,0.8)' : 'rgba(16,185,129,0.8)';
    el.style.display = 'block';
    clearTimeout(window._toastTimer);
    window._toastTimer = setTimeout(() => { el.style.display = 'none'; }, 3600);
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
        return `<span class="badge badge-ok">${escapeHtml(s.replace(/_/g, ' '))}</span>`;
    if (['PENDING_APPROVAL', 'PENDING', 'PAYMENT_PENDING', 'CASH_DUE_AT_COUNTER', 'REFUND_PENDING', 'PREPARING', 'ACCEPTED', 'CANCEL_REQUESTED', 'RESERVED', 'PARTIALLY_REFUNDED', 'MEDIUM'].includes(s))
        return `<span class="badge badge-warn">${escapeHtml(s.replace(/_/g, ' '))}</span>`;
    if (['REJECTED', 'CANCELLED', 'PAYMENT_FAILED', 'PAYMENT_EXPIRED', 'REFUND_FAILED', 'CRITICAL', 'HIGH', 'OCCUPIED', 'ESCALATED', 'OPEN'].includes(s))
        return `<span class="badge badge-danger">${escapeHtml(s.replace(/_/g, ' '))}</span>`;
    return `<span class="badge badge-info">${escapeHtml(s.replace(/_/g, ' '))}</span>`;
}

function emptyBox(icon, msg) {
    return `<div class="empty-state"><i class="fa-solid ${icon}"></i>${msg}</div>`;
}

// ==================== SHELL & NAVIGATION ====================
function toggleSidebar(open) {
    document.getElementById('sidebar').classList.toggle('open', open);
    document.getElementById('sidebarBackdrop').classList.toggle('show', open);
}

function switchView(view) {
    currentView = view;
    document.querySelectorAll('.nav-link').forEach(b => b.classList.toggle('active', b.dataset.view === view));
    document.querySelectorAll('.view').forEach(v => v.classList.toggle('active', v.id === `view-${view}`));
    const meta = VIEW_META[view] || { title: 'AAS Restaurant', sub: '' };
    document.getElementById('pageTitle').textContent = meta.title;
    document.getElementById('pageSubtitle').textContent = meta.sub;
    toggleSidebar(false);
    refreshCurrentView();
}

function refreshCurrentView() {
    if (currentView === 'chat') { loadThreadHistory(currentThreadId, false); refreshCustomerOrders(); refreshMenu(); }
    else if (currentView === 'menu') refreshMenu();
    else if (currentView === 'overview') loadAnalytics();
    else if (currentView === 'approvals') loadApprovals();
    else if (currentView === 'orders') refreshOrders();
    else if (currentView === 'kitchen') loadKitchen();
    else if (currentView === 'tables') loadTables();
    else if (currentView === 'payments') loadPayments();
    else if (currentView === 'complaints') loadComplaints();
    else if (currentView === 'inventory') refreshMenu();
    else if (currentView === 'admin') { loadAdminData(); renderDiagram(); }
}

// ==================== INIT ====================
document.addEventListener('DOMContentLoaded', async () => {
    const threadSelect = document.getElementById('threadIdSelect');
    currentThreadId = threadSelect.value;

    document.querySelectorAll('.nav-link').forEach(btn => {
        btn.addEventListener('click', () => switchView(btn.dataset.view));
    });

    document.getElementById('sendBtn').addEventListener('click', sendMessage);
    document.getElementById('userInput').addEventListener('keypress', e => { if (e.key === 'Enter') sendMessage(); });
    document.getElementById('loginPassword').addEventListener('keypress', e => { if (e.key === 'Enter') doLogin(); });
    document.getElementById('resetDbBtn').addEventListener('click', resetSystem);

    threadSelect.addEventListener('change', () => {
        currentThreadId = threadSelect.value;
        loadThreadHistory(currentThreadId);
        refreshCustomerOrders();
    });

    await checkAuth();
    await refreshMenu();
    loadTables();
    loadThreadHistory(currentThreadId, true);
    refreshCustomerOrders();

    // Auto-sync live customer chat & orders when manager/kitchen updates from another tab or phone
    setInterval(() => {
        if (document.hidden || isSending) return;
        if (currentView === 'chat') {
            loadThreadHistory(currentThreadId, false);
            refreshCustomerOrders();
        }
    }, 5000);
});

// ==================== AUTH ====================
function openLoginModal() {
    document.getElementById('loginModal').style.display = 'flex';
    document.getElementById('loginUsername').focus();
}
function closeLoginModal() {
    document.getElementById('loginModal').style.display = 'none';
}

async function checkAuth() {
    const { ok, data } = await apiFetch('/auth/me');
    currentUser = (ok && data.authenticated) ? data.user : null;
    renderAuthUI();
    if (currentUser) refreshAllStaffViews();
}

function renderAuthUI() {
    const side = document.getElementById('sidebarAuthArea');
    const top = document.getElementById('topbarAuthBtn');
    const addCard = document.getElementById('addDishCard');

    if (currentUser) {
        const init = escapeHtml((currentUser.username || 'U')[0].toUpperCase());
        side.innerHTML = `
            <div class="auth-user-mini">
                <div class="auth-avatar">${init}</div>
                <div class="auth-user-meta">
                    <div class="auth-user-name">${escapeHtml(currentUser.username)}</div>
                    <div class="auth-user-role">${escapeHtml(currentUser.role)}</div>
                </div>
                <button class="icon-btn" onclick="doLogout()" title="Sign out"><i class="fa-solid fa-right-from-bracket"></i></button>
            </div>
        `;
        top.innerHTML = '';
        if (addCard) addCard.style.display = ['ADMIN', 'MANAGER'].includes(currentUser.role) ? 'block' : 'none';
    } else {
        side.innerHTML = `<button class="btn btn-primary btn-block" onclick="openLoginModal()"><i class="fa-solid fa-lock"></i> Staff Login</button>`;
        top.innerHTML = `<button class="btn btn-primary btn-sm" onclick="openLoginModal()"><i class="fa-solid fa-lock"></i> <span class="hide-sm">Staff Login</span></button>`;
        if (addCard) addCard.style.display = 'none';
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
        errEl.textContent = data.detail || 'Invalid credentials.';
        errEl.style.display = 'block';
        return;
    }
    authToken = data.token;
    localStorage.setItem('aas_staff_token', authToken);
    currentUser = data.user;
    closeLoginModal();
    document.getElementById('loginPassword').value = '';
    showToast(`Welcome back, ${currentUser.username} (${currentUser.role})`);
    renderAuthUI();
    refreshAllStaffViews();
    refreshCurrentView();
}

async function doLogout() {
    await apiFetch('/auth/logout', { method: 'POST' });
    authToken = null;
    currentUser = null;
    localStorage.removeItem('aas_staff_token');
    updateNavBadge('navPendingBadge', 0);
    updateNavBadge('navSafetyBadge', 0);
    renderAuthUI();
    showToast('Signed out.');
    refreshCurrentView();
}

function updateNavBadge(id, count) {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = count;
    el.classList.toggle('show', count > 0);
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
    loadThreadHistory(currentThreadId, false);
}

// ==================== CHAT ====================
function applyQuickPrompt(text) {
    switchView('chat');
    const inp = document.getElementById('userInput');
    inp.value = text;
    inp.focus();
}

function appendMessage(sender, htmlOrText) {
    const area = document.getElementById('chatArea');
    const isBot = sender === 'bot';
    const div = document.createElement('div');
    div.className = `message ${isBot ? 'bot-message' : 'user-message'}`;
    div.innerHTML = `
        <div class="msg-avatar">${isBot ? '<i class="fa-solid fa-robot"></i>' : '<i class="fa-solid fa-user"></i>'}</div>
        <div class="msg-content-wrapper">
            <div class="msg-sender">${isBot ? 'AAS AI Concierge' : 'You'}</div>
            <div class="msg-text">${isBot ? htmlOrText : escapeHtml(htmlOrText)}</div>
        </div>
    `;
    area.appendChild(div);
    area.scrollTop = area.scrollHeight;
}

async function loadThreadHistory(threadId, force = true) {
    const { ok, data } = await apiFetch(`/history/${encodeURIComponent(threadId)}`);
    const messages = (ok && Array.isArray(data.messages)) ? data.messages : [];
    // Skip re-rendering during background polling if nothing changed (prevents scroll jump)
    if (!force && lastHistoryThread === threadId && messages.length === lastHistoryCount) {
        return;
    }
    lastHistoryThread = threadId;
    lastHistoryCount = messages.length;
    const area = document.getElementById('chatArea');
    area.innerHTML = '';
    appendMessage('bot', `Welcome to <strong>AAS Restaurant</strong>! Active session: <code>${escapeHtml(threadId)}</code>.<br>Ask for our menu, order in <strong>English, Hindi, or Hinglish</strong>, request dine-in tables, pay via <strong>UPI QR / Cash</strong>, or report any issue.`);
    messages.forEach(m => appendMessage(m.sender, m.sender === 'bot' ? formatBotMarkdown(m.text) : m.text));
}

async function sendMessage() {
    if (isSending) return;
    const inp = document.getElementById('userInput');
    const btn = document.getElementById('sendBtn');
    const text = inp.value.trim();
    if (!text) return;

    isSending = true;
    btn.disabled = true;
    inp.disabled = true;
    appendMessage('user', text);
    inp.value = '';

    const area = document.getElementById('chatArea');
    const typingId = 'typing_' + Date.now();
    const tDiv = document.createElement('div');
    tDiv.id = typingId;
    tDiv.className = 'message bot-message';
    tDiv.innerHTML = `<div class="msg-avatar"><i class="fa-solid fa-robot"></i></div><div class="msg-content-wrapper"><div class="msg-text"><div class="typing-indicator"><div class="typing-dot"></div><div class="typing-dot"></div><div class="typing-dot"></div></div></div></div>`;
    area.appendChild(tDiv);
    area.scrollTop = area.scrollHeight;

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
        lastHistoryCount = -1; // Force next sync to include new server-persisted messages
        if (data.requires_manager) {
            appendMessage('bot', `<strong>⚠️ HITL Approval Required:</strong> Order #${data.order_id} has been sent to the Manager Approvals queue.`);
        }
        refreshMenu();
        refreshCustomerOrders();
        loadTables();
        if (currentUser) refreshAllStaffViews();
    } catch (_) {
        document.getElementById(typingId)?.remove();
        appendMessage('bot', '❌ Network error. Please try again.');
    } finally {
        isSending = false;
        btn.disabled = false;
        inp.disabled = false;
        inp.focus();
    }
}

// ==================== CUSTOMER ORDERS & PAYMENT MODAL ====================
async function refreshCustomerOrders() {
    const el = document.getElementById('customerOrdersList');
    const { ok, data } = await apiFetch(`/my-orders/${encodeURIComponent(currentThreadId)}`);
    if (!ok || !data.orders || data.orders.length === 0) {
        el.innerHTML = emptyBox('fa-bag-shopping', 'No orders in this session yet.');
        return;
    }
    el.innerHTML = data.orders.map(o => `
        <div class="mini-order-card">
            <div class="op-top">
                <strong>Order #${o.order_id} • ${money(o.final_total || o.total_price)}</strong>
                <div style="display:flex;gap:4px;flex-wrap:wrap;">${statusBadge(o.status)} ${statusBadge(o.payment_status)}</div>
            </div>
            <div class="muted-xs">${o.items.map(i => `${escapeHtml(i.name)} ×${i.qty}`).join(', ')}${o.table_number ? ` • Table ${escapeHtml(o.table_number)}` : ` • ${escapeHtml(o.order_type || '')}`}</div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
                ${o.payment_status !== 'PAID' && !['CANCELLED', 'REJECTED'].includes(o.status) ? `
                    <button class="btn btn-primary btn-sm" onclick="openUpiQrPayment(${o.order_id})"><i class="fa-solid fa-qrcode"></i> Pay UPI QR</button>
                    <button class="btn btn-success btn-sm" onclick="selectCashAtCounter(${o.order_id})"><i class="fa-solid fa-money-bill-wave"></i> Cash</button>
                ` : ''}
                ${!['CANCELLED', 'COMPLETED', 'DELIVERED', 'SERVED', 'REJECTED'].includes(o.status) ? `<button class="btn btn-danger btn-sm" onclick="customerCancel(${o.order_id})">Cancel</button>` : ''}
            </div>
        </div>
    `).join('');
}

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
    if (!ok) return showToast(data.detail || 'Could not generate UPI QR', true);
    const p = data.payment;
    const links = data.app_links || {};
    const vpa = p.vpa || 'mohammadali8587@sbi';
    const payee = p.payee_name || 'AZHAR ALI';

    document.getElementById('payModalTitle').innerHTML = `<i class="fa-solid fa-qrcode"></i> Pay Order #${orderId} — ${money(p.amount)}`;
    document.getElementById('payModalBody').innerHTML = `
        <p class="muted-xs">Scan using <strong>GPay, PhonePe, Paytm, BHIM</strong> or any UPI app</p>
        <div class="qr-box"><img src="${escapeHtml(data.qr_url)}?t=${Date.now()}" alt="Dynamic UPI QR"></div>
        <div style="font-weight:700;">${escapeHtml(payee)}</div>
        <div class="upi-id-pill">
            <code>${escapeHtml(vpa)}</code>
            <button class="icon-btn" style="width:26px;height:26px;" onclick="copyText('${escapeHtml(vpa)}', 'UPI ID')"><i class="fa-regular fa-copy"></i></button>
        </div>
        <div class="muted-xs" style="margin-top:4px;">Ref: <code>${escapeHtml(p.transaction_ref)}</code> • Expires in <strong id="qrTimer">--:--</strong></div>
        <div class="upi-apps-row">
            <a class="btn btn-primary btn-sm" href="${escapeHtml(links.gpay || links.upi)}">Google Pay</a>
            <a class="btn btn-primary btn-sm" href="${escapeHtml(links.phonepe || links.upi)}">PhonePe</a>
            <a class="btn btn-primary btn-sm" href="${escapeHtml(links.paytm || links.upi)}">Paytm</a>
            <a class="btn btn-success btn-sm" href="${escapeHtml(links.upi || '#')}">Any UPI / BHIM</a>
        </div>
        <div class="pay-warning">
            <i class="fa-solid fa-shield-halved"></i> <strong>Payment Protection:</strong> Screenshots or claims are never accepted as proof. Enter your 12-digit UTR after paying exact <strong>${money(p.amount)}</strong>; order marks <strong>PAID</strong> only after our manager verifies bank receipt.
        </div>
        <div style="display:flex;gap:8px;margin-top:10px;">
            <input type="text" id="utrInput" class="input-field" placeholder="12-digit UPI UTR / Ref No.">
            <button class="btn btn-success btn-sm" onclick="submitUtr(${p.payment_id})">Submit UTR</button>
        </div>
        <button class="btn btn-ghost btn-block btn-sm" style="margin-top:10px;" onclick="selectCashAtCounter(${orderId})">
            <i class="fa-solid fa-money-bill-wave"></i> Prefer Cash? Pay at Counter
        </button>
    `;
    document.getElementById('paymentModal').style.display = 'flex';
    refreshCustomerOrders();

    clearInterval(_qrExpiryTimer);
    if (p.expires_at) {
        const expMs = new Date(p.expires_at).getTime();
        const tick = () => {
            const left = Math.max(0, Math.floor((expMs - Date.now()) / 1000));
            const el = document.getElementById('qrTimer');
            if (!el) return clearInterval(_qrExpiryTimer);
            el.textContent = left > 0 ? `${String(Math.floor(left / 60)).padStart(2, '0')}:${String(left % 60).padStart(2, '0')}` : 'EXPIRED';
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
        loadThreadHistory(currentThreadId, true);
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
            <strong>Order #${orderId}</strong> • Amount Due: <strong>${money(p.amount)}</strong><br>
            Reference: <code>${escapeHtml(p.transaction_ref)}</code><br><br>
            Please visit the <strong>AAS Restaurant Counter</strong>, share Order ID <strong>#${orderId}</strong>, and pay <strong>${money(p.amount)}</strong> in cash.<br><br>
            <em>Status stays <strong>CASH DUE AT COUNTER</strong> until our staff confirms cash collection.</em>
        </div>
        <button class="btn btn-primary btn-block" onclick="closePaymentModal()">Got It</button>
    `;
    document.getElementById('paymentModal').style.display = 'flex';
    refreshCustomerOrders();
    loadThreadHistory(currentThreadId, true);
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

// ==================== MENU CARDS & INVENTORY ====================
async function refreshMenu() {
    const { ok, data } = await apiFetch('/menu?include_inactive=true');
    if (!ok) return;
    cachedMenu = data.menu || [];

    // Chat popular dishes widget
    const quickEl = document.getElementById('chatQuickMenu');
    if (quickEl) {
        quickEl.innerHTML = cachedMenu.filter(i => i.is_active && !i.is_quarantined && i.available_qty > 0).slice(0, 5).map(i => `
            <div class="mini-menu-row">
                <div style="display:flex;align-items:center;gap:9px;min-width:0;">
                    <span style="font-size:1.3rem;">${dishEmoji(i.name, i.category)}</span>
                    <div style="min-width:0;">
                        <div style="font-size:0.83rem;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(i.name)}</div>
                        <div class="muted-xs">${money(i.price)} • ${i.available_qty} left</div>
                    </div>
                </div>
                <button class="btn btn-ghost btn-sm" onclick="applyQuickPrompt('I want 1 ${escapeHtml(i.name).replace(/'/g, '')}')">Order</button>
            </div>
        `).join('') || emptyBox('fa-utensils', 'Menu is empty.');
    }

    // Category filter pills
    const cats = ['ALL', ...new Set(cachedMenu.map(i => i.category || 'Main'))];
    const filterEl = document.getElementById('menuCategoryFilters');
    if (filterEl) {
        filterEl.innerHTML = cats.map(c => `<button class="filter-pill ${selectedMenuCat === c ? 'active' : ''}" onclick="setMenuCategory('${escapeHtml(c).replace(/'/g, '')}')">${escapeHtml(c)}</button>`).join('');
    }
    filterMenuCards();

    // Inventory table
    const tbody = document.getElementById('inventoryBody');
    const isMgr = currentUser && ['MANAGER', 'ADMIN'].includes(currentUser.role);
    if (tbody) {
        tbody.innerHTML = cachedMenu.map(item => {
            const stockB = item.is_quarantined
                ? '<span class="badge badge-danger">Quarantined</span>'
                : item.available_qty > item.reorder_level
                    ? `<span class="badge badge-ok">${item.available_qty} in stock</span>`
                    : item.available_qty > 0
                        ? `<span class="badge badge-warn">${item.available_qty} low</span>`
                        : '<span class="badge badge-danger">Out of stock</span>';
            const acts = isMgr
                ? `<div style="display:flex;gap:6px;">
                    <button class="btn btn-sm ${item.is_quarantined ? 'btn-success' : 'btn-danger'}" onclick="toggleQuarantine(${item.item_id}, ${!item.is_quarantined})">${item.is_quarantined ? 'Release' : 'Quarantine'}</button>
                    <button class="btn btn-sm btn-warning" onclick="recordWastePrompt(${item.item_id}, '${escapeHtml(item.name).replace(/'/g, '')}')">Waste</button>
                   </div>`
                : '<span class="muted-xs">Read-only</span>';
            return `
                <tr>
                    <td><strong>${dishEmoji(item.name, item.category)} ${escapeHtml(item.name)}</strong><span class="muted-xs">${escapeHtml(item.description || '')}</span></td>
                    <td>${escapeHtml(item.category || 'Main')}</td>
                    <td><strong>${money(item.price)}</strong></td>
                    <td style="color:var(--text-muted);">${money(item.cost_price || 0)}</td>
                    <td>${stockB}</td>
                    <td>${item.is_active ? statusBadge('AVAILABLE').replace('AVAILABLE', 'ACTIVE') : '<span class="badge badge-danger">Inactive</span>'}</td>
                    <td>${acts}</td>
                </tr>
            `;
        }).join('');
    }

    // Inventory ledger
    const txBody = document.getElementById('inventoryTxBody');
    if (txBody) {
        if (!currentUser) {
            txBody.innerHTML = `<tr><td colspan="6">${emptyBox('fa-lock', 'Sign in as staff to view inventory movements.')}</td></tr>`;
        } else {
            const tx = await apiFetch('/inventory/transactions?limit=30');
            txBody.innerHTML = (tx.ok && tx.data.transactions && tx.data.transactions.length)
                ? tx.data.transactions.map(t => `
                    <tr>
                        <td>${statusBadge(t.tx_type)}</td>
                        <td><strong>${escapeHtml(t.item_name)}</strong></td>
                        <td style="color:${t.change_qty >= 0 ? 'var(--emerald)' : '#fda4af'};font-weight:700;">${t.change_qty >= 0 ? '+' : ''}${t.change_qty}</td>
                        <td>${t.balance_after}</td>
                        <td style="color:var(--text-muted);">${escapeHtml(t.reason || '')}</td>
                        <td>${escapeHtml(t.actor)}</td>
                    </tr>
                `).join('')
                : `<tr><td colspan="6">${emptyBox('fa-clock-rotate-left', 'No inventory movements yet.')}</td></tr>`;
        }
    }
}

function setMenuCategory(cat) {
    selectedMenuCat = cat;
    document.querySelectorAll('#menuCategoryFilters .filter-pill').forEach(p => p.classList.toggle('active', p.textContent === cat));
    filterMenuCards();
}

function filterMenuCards() {
    const grid = document.getElementById('menuCardGrid');
    if (!grid) return;
    const q = (document.getElementById('menuSearchInput')?.value || '').toLowerCase().trim();
    const list = cachedMenu.filter(i => {
        if (!i.is_active) return false;
        if (selectedMenuCat !== 'ALL' && (i.category || 'Main') !== selectedMenuCat) return false;
        if (q && !`${i.name} ${i.category} ${i.description}`.toLowerCase().includes(q)) return false;
        return true;
    });
    if (!list.length) {
        grid.innerHTML = emptyBox('fa-magnifying-glass', 'No matching dishes found.');
        return;
    }
    grid.innerHTML = list.map(i => {
        const pct = Math.min(100, Math.round((i.available_qty / 30) * 100));
        const fillCls = i.available_qty <= 0 ? 'empty' : (i.available_qty <= i.reorder_level ? 'low' : '');
        const badge = i.is_quarantined
            ? '<span class="badge badge-danger">Quarantined</span>'
            : i.available_qty <= 0
                ? '<span class="badge badge-danger">Sold Out</span>'
                : i.available_qty <= i.reorder_level
                    ? '<span class="badge badge-warn">Low Stock</span>'
                    : '<span class="badge badge-ok">Available</span>';
        return `
            <div class="dish-card">
                <div class="dish-banner ${catClass(i.category)}">
                    <span class="dish-emoji">${dishEmoji(i.name, i.category)}</span>
                    ${badge}
                </div>
                <div class="dish-body">
                    <div class="dish-title-row">
                        <span class="dish-name">${escapeHtml(i.name)}</span>
                        <span class="dish-price">${money(i.price)}</span>
                    </div>
                    <p class="dish-desc">${escapeHtml(i.description || 'Freshly prepared at AAS Restaurant.')}</p>
                    <div class="stock-bar-wrap">
                        <div class="stock-bar-meta"><span>${escapeHtml(i.category || 'Main')}</span><span>${i.available_qty} left</span></div>
                        <div class="stock-track"><div class="stock-fill ${fillCls}" style="width:${pct}%;"></div></div>
                    </div>
                    <button class="btn btn-primary btn-sm btn-block" ${i.is_quarantined || i.available_qty <= 0 ? 'disabled' : ''} onclick="applyQuickPrompt('I want 1 ${escapeHtml(i.name).replace(/'/g, '')}')">
                        <i class="fa-solid fa-plus"></i> Order via AI
                    </button>
                </div>
            </div>
        `;
    }).join('');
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
    if (ok) { document.getElementById('newItemName').value = ''; refreshMenu(); }
}

async function toggleQuarantine(itemId, q) {
    const reason = prompt(`Reason to ${q ? 'quarantine (stop serving)' : 'release'} item #${itemId}?`, q ? 'Food safety inspection' : 'Cleared');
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
    if (!ok) { el.innerHTML = emptyBox('fa-lock', escapeHtml(data.detail || 'Sign in as Manager or Admin to view verified P&L analytics.')); return; }

    const kpis = [
        { label: "Today's Revenue", val: money(data.today_revenue), icon: 'fa-indian-rupee-sign', tone: 'green' },
        { label: 'Net Verified Revenue', val: money(data.net_revenue), icon: 'fa-sack-dollar', tone: 'green' },
        { label: 'Est. Gross Profit', val: money(data.estimated_profit), icon: 'fa-chart-line', tone: 'purple' },
        { label: 'Food Cost %', val: `${data.food_cost_percent}%`, icon: 'fa-percent', tone: 'sky' },
        { label: 'Tax Collected', val: money(data.tax_collected), icon: 'fa-landmark', tone: 'purple' },
        { label: 'Refunds Issued', val: money(data.refund_amount), icon: 'fa-rotate-left', tone: 'red' },
        { label: 'Outstanding Unpaid', val: money(data.outstanding_payment_amount), icon: 'fa-hourglass-half', tone: 'amber' },
        { label: 'Paid Orders', val: data.paid_orders, icon: 'fa-circle-check', tone: 'green' },
        { label: 'Pending Orders', val: data.pending_orders, icon: 'fa-clock', tone: 'amber' },
        { label: 'Cancelled Orders', val: data.cancelled_orders, icon: 'fa-ban', tone: 'red' },
        { label: 'Food Waste Units', val: data.food_waste_units, icon: 'fa-trash', tone: 'amber' },
        { label: 'Open Safety Incidents', val: data.open_food_safety_incidents, icon: 'fa-shield-virus', tone: data.open_food_safety_incidents > 0 ? 'red' : 'green' },
    ];

    updateNavBadge('navSafetyBadge', data.open_food_safety_incidents || 0);

    const maxQty = Math.max(1, ...(data.best_sellers || []).map(b => b.total_qty));
    const sellersHtml = (data.best_sellers || []).length
        ? data.best_sellers.map(b => `
            <div class="seller-row">
                <div class="seller-row-top"><span><strong>${escapeHtml(b.item_name)}</strong></span><span>${b.total_qty} sold • ${money(b.sales)}</span></div>
                <div class="stock-track"><div class="stock-fill" style="width:${Math.round((b.total_qty / maxQty) * 100)}%;background:var(--primary-gradient);"></div></div>
            </div>
        `).join('')
        : emptyBox('fa-chart-simple', 'No sales data recorded yet.');

    const alertsHtml = (data.suspicious_alerts || []).length
        ? data.suspicious_alerts.map(a => `<div class="op-note" style="margin-bottom:8px;">${statusBadge(a.severity)} ${escapeHtml(a.message)}</div>`).join('')
        : emptyBox('fa-shield-check', 'No suspicious activity or critical alerts.');

    const unpaidHint = (data.paid_orders === 0 && data.outstanding_payment_amount > 0)
        ? `<div class="op-callout" style="margin-bottom:16px;"><i class="fa-solid fa-circle-info"></i> <strong>Why is Verified Revenue ₹0?</strong> You have <strong>${money(data.outstanding_payment_amount)}</strong> in unpaid/pending orders. Go to <strong>Payments &amp; UPI</strong> and click <strong>Verify &amp; Paid</strong> (or <strong>Cash Collected</strong>) after confirming real receipt — revenue updates immediately!</div>`
        : '';

    const cashByStaffHtml = (data.cash_by_staff || []).length
        ? data.cash_by_staff.map(s => `<div class="seller-row"><div class="seller-row-top"><span><strong>${escapeHtml(s.staff || 'staff')}</strong> (${s.tx_count} cash orders)</span><span><strong>${money(s.cash_total)}</strong></span></div></div>`).join('')
        : emptyBox('fa-cash-register', 'No cash collected today.');

    el.innerHTML = `
        ${unpaidHint}
        <div class="kpi-grid">
            ${kpis.map(k => `
                <div class="kpi-card">
                    <div><div class="kpi-label">${k.label}</div><div class="kpi-val">${k.val}</div></div>
                    <div class="kpi-icon ${k.tone}"><i class="fa-solid ${k.icon}"></i></div>
                </div>
            `).join('')}
        </div>
        <div class="card" style="margin-bottom:18px;">
            <div class="card-header">
                <h3><i class="fa-solid fa-shield-halved"></i> Anti-Theft &amp; Cash Drawer Reconciliation (Today)</h3>
                <span class="badge badge-ok">Maker-Checker Active</span>
            </div>
            <div class="card-body">
                <div class="kpi-grid" style="margin-bottom:12px;">
                    <div class="kpi-card"><div><div class="kpi-label">Expected Cash in Drawer</div><div class="kpi-val">${money(data.expected_cash_drawer)}</div><span class="muted-xs">Collected ${money(data.cash_collected_today)} − Cash Refunds ${money(data.cash_refunded_today)}</span></div><div class="kpi-icon green"><i class="fa-solid fa-cash-register"></i></div></div>
                    <div class="kpi-card"><div><div class="kpi-label">Verified UPI (Bank)</div><div class="kpi-val">${money(data.upi_verified_today)}</div><span class="muted-xs">12-digit UTR verified</span></div><div class="kpi-icon sky"><i class="fa-solid fa-qrcode"></i></div></div>
                    <div class="kpi-card"><div><div class="kpi-label">Unpaid Food Released</div><div class="kpi-val">${data.unpaid_food_released_count || 0}</div><span class="muted-xs">Served/Delivered without payment</span></div><div class="kpi-icon ${(data.unpaid_food_released_count || 0) > 0 ? 'red' : 'green'}"><i class="fa-solid fa-eye"></i></div></div>
                    <div class="kpi-card"><div><div class="kpi-label">Daily Waste / Failed Logins</div><div class="kpi-val">${data.waste_today_units || 0} / ${data.failed_logins_today || 0}</div><span class="muted-xs">Escalate excessive write-offs</span></div><div class="kpi-icon amber"><i class="fa-solid fa-user-secret"></i></div></div>
                </div>
                <div class="muted-xs" style="margin-bottom:6px;font-weight:600;">CASH COLLECTED BY STAFF TODAY:</div>
                ${cashByStaffHtml}
            </div>
        </div>
        <div class="two-col-grid">
            <div class="card"><div class="card-header"><h3><i class="fa-solid fa-trophy"></i> Best-Selling Items</h3></div><div class="card-body">${sellersHtml}</div></div>
            <div class="card"><div class="card-header"><h3><i class="fa-solid fa-bell"></i> Risk &amp; Theft Alerts</h3></div><div class="card-body">${alertsHtml}</div></div>
        </div>
    `;
}

// ==================== APPROVALS (HITL) ====================
async function loadApprovals() {
    const queue = document.getElementById('hitlQueue');
    const tbody = document.getElementById('allApprovalsBody');
    const [ordRes, appRes] = await Promise.all([apiFetch('/orders'), apiFetch('/approvals?status=ALL')]);
    if (!ordRes.ok || !appRes.ok) {
        queue.innerHTML = emptyBox('fa-lock', 'Sign in as Manager or Admin to review HITL approvals.');
        tbody.innerHTML = '';
        return;
    }

    const pendingOrders = (ordRes.data.orders || []).filter(o => o.status === 'PENDING_APPROVAL');
    const nonOrder = (appRes.data.approvals || []).filter(a => a.status === 'PENDING' && a.action_type !== 'ORDER_APPROVAL');
    updateNavBadge('navPendingBadge', pendingOrders.length + nonOrder.length);

    let cards = '';
    pendingOrders.forEach(o => {
        const boxes = o.items.map(i => `<label class="check-item"><input type="checkbox" class="hitl-check-${o.order_id}" value="${escapeHtml(i.name)}" checked><span>${escapeHtml(i.name)} <strong>×${i.qty}</strong></span></label>`).join('');
        cards += `
            <div class="op-card pending">
                <div class="op-top">
                    <div><div class="op-title">Order #${o.order_id} • ${money(o.final_total)}</div><div class="op-sub">${escapeHtml(o.order_type)}${o.table_number ? ` • Table ${escapeHtml(o.table_number)}` : ''} • ${escapeHtml(o.customer_thread_id)}</div></div>
                    ${statusBadge('PENDING_APPROVAL')}
                </div>
                <div style="display:flex;flex-direction:column;gap:5px;">${boxes}</div>
                <div class="muted-xs">Subtotal ${money(o.subtotal)} + Tax ${money(o.tax_amount)}</div>
                <input class="note-input" id="note-${o.order_id}" placeholder="Optional manager remarks...">
                <div class="op-actions">
                    <button class="btn btn-danger btn-sm" onclick="decideOrder(${o.order_id}, 'reject')"><i class="fa-solid fa-xmark"></i> Reject All</button>
                    <button class="btn btn-success btn-sm" onclick="approveOrderWithSelection(${o.order_id})"><i class="fa-solid fa-check"></i> Approve Selected</button>
                </div>
            </div>
        `;
    });

    nonOrder.forEach(a => {
        cards += `
            <div class="op-card ${a.risk_level === 'CRITICAL' ? 'critical' : 'pending'}">
                <div class="op-top">
                    <div><div class="op-title">#${a.approval_id} ${escapeHtml(a.action_type.replace(/_/g, ' '))}</div><div class="op-sub">${escapeHtml(a.entity_type)} #${a.entity_id} • ${money(a.order_amount)}</div></div>
                    ${statusBadge(a.risk_level)}
                </div>
                <div class="op-items">${escapeHtml(a.reason)}</div>
                <div class="op-callout"><i class="fa-solid fa-robot"></i> ${escapeHtml(a.ai_recommendation)}</div>
                <input class="note-input" id="gen-note-${a.approval_id}" placeholder="Manager remarks...">
                <div class="op-actions">
                    <button class="btn btn-danger btn-sm" onclick="decideGeneric(${a.approval_id}, 'reject')">Reject</button>
                    <button class="btn btn-success btn-sm" onclick="decideGeneric(${a.approval_id}, 'approve')">Approve</button>
                </div>
            </div>
        `;
    });

    queue.innerHTML = cards || emptyBox('fa-circle-check', 'All caught up! No pending manager approvals.');
    tbody.innerHTML = (appRes.data.approvals || []).slice(0, 25).map(a => `
        <tr>
            <td><strong>#${a.approval_id}</strong></td>
            <td>${escapeHtml(a.action_type)}</td>
            <td>${escapeHtml(a.entity_type)} #${a.entity_id}</td>
            <td>${statusBadge(a.risk_level)}</td>
            <td>${statusBadge(a.status)}</td>
            <td>${escapeHtml(a.decided_by || '—')}</td>
            <td style="color:var(--text-muted);">${escapeHtml(a.remarks || '—')}</td>
        </tr>
    `).join('') || `<tr><td colspan="7">${emptyBox('fa-clock', 'No approval records yet.')}</td></tr>`;
}

async function approveOrderWithSelection(orderId) {
    const boxes = document.querySelectorAll(`.hitl-check-${orderId}`);
    const checked = [];
    boxes.forEach(b => { if (b.checked) checked.push(b.value); });
    if (!checked.length) return showToast('Select at least 1 item or click Reject All', true);
    const note = (document.getElementById(`note-${orderId}`)?.value || '').trim();
    const url = checked.length === boxes.length ? '/approve' : '/partial-approve';
    const body = checked.length === boxes.length ? { order_id: orderId, decision: 'approve', note } : { order_id: orderId, approved_items: checked, note };
    const { ok, data } = await apiFetch(url, { method: 'POST', body: JSON.stringify(body) });
    showToast(ok ? `Order #${orderId} approved!` : (data.detail || 'Approval failed'), !ok);
    refreshAllStaffViews();
    refreshCustomerOrders();
}

async function decideOrder(orderId, decision) {
    const note = (document.getElementById(`note-${orderId}`)?.value || '').trim();
    const { ok, data } = await apiFetch('/approve', { method: 'POST', body: JSON.stringify({ order_id: orderId, decision, note }) });
    showToast(ok ? `Order #${orderId} ${decision}ed.` : (data.detail || 'Failed'), !ok);
    refreshAllStaffViews();
    refreshCustomerOrders();
}

async function decideGeneric(approvalId, decision) {
    const remarks = (document.getElementById(`gen-note-${approvalId}`)?.value || '').trim();
    const { ok, data } = await apiFetch(`/approvals/${approvalId}/decide`, { method: 'POST', body: JSON.stringify({ decision, remarks }) });
    showToast(data.message || data.detail, !ok);
    refreshAllStaffViews();
}

// ==================== LIVE ORDERS ====================
function setOrderFilter(f) {
    selectedOrderFilter = f;
    document.querySelectorAll('#orderStatusFilters .filter-pill').forEach(p => p.classList.toggle('active', p.dataset.filter === f));
    renderOrdersList();
}

async function refreshOrders() {
    const el = document.getElementById('ordersList');
    const { ok, data } = await apiFetch('/orders');
    if (!ok) { el.innerHTML = emptyBox('fa-lock', escapeHtml(data.detail || 'Sign in as staff to view all orders.')); return; }
    cachedOrders = data.orders || [];
    renderOrdersList();
}

function renderOrdersList() {
    const el = document.getElementById('ordersList');
    const list = selectedOrderFilter === 'ALL' ? cachedOrders : cachedOrders.filter(o => o.status === selectedOrderFilter);
    el.innerHTML = list.map(o => `
        <div class="op-card ${o.status === 'PENDING_APPROVAL' ? 'pending' : (o.status === 'CANCELLED' ? 'critical' : 'ok')}">
            <div class="op-top">
                <div><div class="op-title">Order #${o.order_id} • ${money(o.final_total)}</div><div class="op-sub">${escapeHtml(o.order_type)}${o.table_number ? ` • Table ${escapeHtml(o.table_number)}` : ''} • ${escapeHtml(o.customer_thread_id)}</div></div>
                <div style="display:flex;gap:5px;flex-wrap:wrap;">${statusBadge(o.status)} ${statusBadge(o.payment_status)}</div>
            </div>
            <div class="op-items">${o.items.map(i => `${escapeHtml(i.name)} <strong>×${i.qty}</strong>`).join(' • ')}</div>
            <div class="muted-xs">Subtotal ${money(o.subtotal)} • Tax ${money(o.tax_amount)} • Disc ${money(o.discount_amount)}${o.delay_minutes ? ` • Est Delay ${o.delay_minutes}m` : ''}</div>
            ${o.manager_note ? `<div class="op-note">${escapeHtml(o.manager_note)}</div>` : ''}
            <div class="op-actions">
                ${['APPROVED', 'READY'].includes(o.status) ? `<button class="btn btn-success btn-sm" onclick="kitchenMove(${o.order_id}, 'DELIVERED')"><i class="fa-solid fa-truck"></i> Mark Delivered</button>` : ''}
                ${['SERVED', 'DELIVERED'].includes(o.status) ? `<button class="btn btn-primary btn-sm" onclick="kitchenMove(${o.order_id}, 'COMPLETED')"><i class="fa-solid fa-flag-checkered"></i> Complete &amp; Free Table</button>` : ''}
                ${['PENDING_APPROVAL', 'APPROVED', 'ACCEPTED', 'PREPARING', 'READY', 'CANCEL_REQUESTED'].includes(o.status) ? `<button class="btn btn-danger btn-sm" onclick="staffCancel(${o.order_id})"><i class="fa-solid fa-ban"></i> Cancel</button>` : ''}
            </div>
        </div>
    `).join('') || emptyBox('fa-receipt', 'No orders matching this filter.');
}

async function staffCancel(orderId) {
    const reason = prompt(`Reason to cancel Order #${orderId}?`, 'Manager cancelled');
    if (reason === null) return;
    const { ok, data } = await apiFetch('/cancel', { method: 'POST', body: JSON.stringify({ order_id: orderId, reason }) });
    showToast(data.message || data.detail, !ok);
    refreshAllStaffViews();
    refreshCustomerOrders();
}

// ==================== KITCHEN (KDS) ====================
async function loadKitchen() {
    const el = document.getElementById('kitchenOrdersList');
    const ingEl = document.getElementById('ingredientsList');
    const [kRes, iRes] = await Promise.all([apiFetch('/kitchen/orders'), apiFetch('/ingredients')]);
    if (!kRes.ok) { el.innerHTML = emptyBox('fa-lock', escapeHtml(kRes.data.detail || 'Sign in as Kitchen, Manager, or Admin.')); ingEl.innerHTML = ''; return; }

    el.innerHTML = (kRes.data.orders || []).map(o => `
        <div class="kds-card ${o.status.toLowerCase()}">
            <div class="op-top">
                <div><div class="op-title">Order #${o.order_id}</div><div class="op-sub">${escapeHtml(o.order_type)}${o.table_number ? ` • Table ${escapeHtml(o.table_number)}` : ''}</div></div>
                ${statusBadge(o.status)}
            </div>
            <ul class="kds-items-list">${o.items.map(i => `<li><span>${escapeHtml(i.name)}</span><span class="kds-qty">×${i.qty}</span></li>`).join('')}</ul>
            ${o.delay_minutes ? `<div class="op-note">Est. Delay: ${o.delay_minutes}m (${escapeHtml(o.delay_reason || '')})</div>` : ''}
            <div class="op-actions">
                ${['APPROVED', 'CONFIRMED'].includes(o.status) ? `<button class="btn btn-info btn-sm" onclick="kitchenMove(${o.order_id}, 'ACCEPTED')">Accept</button>` : ''}
                ${['APPROVED', 'CONFIRMED', 'ACCEPTED'].includes(o.status) ? `<button class="btn btn-warning btn-sm" onclick="kitchenMove(${o.order_id}, 'PREPARING')">Start Cooking</button>` : ''}
                ${o.status === 'PREPARING' ? `<button class="btn btn-success btn-sm" onclick="kitchenMove(${o.order_id}, 'READY')">Mark Ready</button>` : ''}
                ${o.status === 'READY' ? `<button class="btn btn-success btn-sm" onclick="kitchenMove(${o.order_id}, 'SERVED')">Served</button>` : ''}
                ${['SERVED', 'DELIVERED'].includes(o.status) ? `<button class="btn btn-primary btn-sm" onclick="kitchenMove(${o.order_id}, 'COMPLETED')">Complete</button>` : ''}
                <button class="btn btn-ghost btn-sm" onclick="reportDelay(${o.order_id})"><i class="fa-regular fa-clock"></i> Delay</button>
            </div>
        </div>
    `).join('') || emptyBox('fa-fire-burner', 'Kitchen queue is clear — no active cooking tickets.');

    if (iRes.ok) {
        ingEl.innerHTML = (iRes.data.ingredients || []).map(ing => `
            <div class="ing-chip">
                <span><strong>${escapeHtml(ing.name)}</strong><span class="muted-xs">${ing.qty_on_hand} ${escapeHtml(ing.unit)}</span></span>
                <button class="btn btn-sm ${ing.is_available ? 'btn-danger' : 'btn-success'}" onclick="toggleIng(${ing.ingredient_id}, ${!ing.is_available})">${ing.is_available ? 'Out' : 'Avail'}</button>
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

// ==================== TABLES ====================
async function loadTables() {
    const el = document.getElementById('tablesGrid');
    const { ok, data } = await apiFetch('/tables');
    if (!ok) return;
    const isStaff = currentUser && ['STAFF', 'MANAGER', 'ADMIN'].includes(currentUser.role);
    el.innerHTML = (data.tables || []).map(t => `
        <div class="table-tile ${t.status.toLowerCase()}">
            <div class="table-icon"><i class="fa-solid fa-chair"></i></div>
            <div class="table-num">${escapeHtml(t.table_number)}</div>
            <div class="muted-xs">${t.capacity} Seats</div>
            ${statusBadge(t.status)}
            ${t.current_order_id ? `<div class="muted-xs">Order #${t.current_order_id}</div>` : ''}
            ${isStaff && t.status !== 'AVAILABLE' ? `<button class="btn btn-ghost btn-sm" onclick="releaseTable('${escapeHtml(t.table_number)}')">Release</button>` : ''}
        </div>
    `).join('');
}

async function releaseTable(tnum) {
    const { ok, data } = await apiFetch(`/tables/${encodeURIComponent(tnum)}/release`, { method: 'POST' });
    showToast(data.message || data.detail, !ok);
    loadTables();
}

// ==================== PAYMENTS & REFUNDS ====================
async function loadPayments() {
    const banner = document.getElementById('paymentsBanner');
    const rEl = document.getElementById('refundsList');
    const pBody = document.getElementById('paymentsTableBody');

    const cfg = await apiFetch('/payments/config');
    if (cfg.ok && banner) {
        const d = cfg.data;
        banner.innerHTML = `
            <div class="pay-banner">
                <div>
                    <strong><i class="fa-solid fa-building-columns"></i> Receiving UPI ID:</strong> <code>${escapeHtml(d.upi_vpa)}</code> (${escapeHtml(d.upi_payee_name)})
                    <span class="muted-xs">Dynamic QR per order • Cash at Counter enabled • Razorpay: ${d.razorpay_enabled ? 'ACTIVE' : 'Optional (not configured)'}</span>
                </div>
                <span class="badge badge-ok">${escapeHtml((d.modes || []).join(' • '))}</span>
            </div>
        `;
    }

    const [pRes, rRes] = await Promise.all([apiFetch('/payments'), apiFetch('/refunds')]);
    if (!pRes.ok) {
        rEl.innerHTML = '';
        pBody.innerHTML = `<tr><td colspan="7">${emptyBox('fa-lock', escapeHtml(pRes.data.detail || 'Sign in as Staff, Manager, or Admin.'))}</td></tr>`;
        return;
    }

    rEl.innerHTML = (rRes.ok ? (rRes.data.refunds || []) : []).filter(r => r.status === 'REFUND_PENDING').map(r => `
        <div class="op-card pending">
            <div class="op-top"><div><div class="op-title">Refund #${r.refund_id} • ${money(r.amount)}</div><div class="op-sub">Order #${r.order_id} • ${escapeHtml(r.reason)}</div></div>${statusBadge(r.status)}</div>
            <div class="op-actions">
                <button class="btn btn-danger btn-sm" onclick="decideRefund(${r.refund_id}, 'reject')">Reject</button>
                <button class="btn btn-success btn-sm" onclick="decideRefund(${r.refund_id}, 'approve')">Approve Refund</button>
            </div>
        </div>
    `).join('');

    pBody.innerHTML = (pRes.data.payments || []).map(p => {
        const pending = ['PAYMENT_PENDING', 'CASH_DUE_AT_COUNTER', 'PAYMENT_EXPIRED'].includes(p.status);
        const btnLabel = p.provider === 'CASH_COUNTER' ? 'Cash Collected' : 'Verify & Paid';
        return `
            <tr>
                <td><code>${escapeHtml(p.transaction_ref)}</code></td>
                <td>#${p.order_id}</td>
                <td>${escapeHtml(p.provider)}</td>
                <td><strong>${money(p.amount)}</strong></td>
                <td>${p.utr_ref ? `<code>${escapeHtml(p.utr_ref)}</code>` : '—'}${p.verified_by ? `<span class="muted-xs">by ${escapeHtml(p.verified_by)}</span>` : ''}</td>
                <td>${statusBadge(p.status)}</td>
                <td>${pending ? `<div style="display:flex;gap:5px;"><button class="btn btn-success btn-sm" onclick="reconcilePay(${p.payment_id}, 'PAID', '${escapeHtml(p.utr_ref || '')}', '${escapeHtml(p.provider)}')">${btnLabel}</button><button class="btn btn-danger btn-sm" onclick="reconcilePay(${p.payment_id}, 'PAYMENT_FAILED', '', '${escapeHtml(p.provider)}')">Fail</button></div>` : '—'}</td>
            </tr>
        `;
    }).join('') || `<tr><td colspan="7">${emptyBox('fa-indian-rupee-sign', 'No payment transactions yet.')}</td></tr>`;
}

async function decideRefund(id, decision) {
    const { ok, data } = await apiFetch(`/refunds/${id}/decide`, { method: 'POST', body: JSON.stringify({ decision, remarks: `${decision}d via dashboard` }) });
    showToast(data.message || data.detail, !ok);
    loadPayments();
    loadAnalytics();
}

async function reconcilePay(id, finalStatus, existingUtr = '', provider = '') {
    let utr = existingUtr;
    if (finalStatus === 'PAID') {
        if (provider === 'UPI_DIRECT' && !/^\d{12}$/.test(utr || '')) {
            const entered = prompt('Enter the verified 12-digit numeric UTR from your SBI / PhonePe / GPay app:');
            if (!entered) return;
            utr = entered.trim();
        }
        if (!confirm(`Confirm ONLY if you actually received this money in your SBI bank/UPI app or cash counter!\n\nMark Payment #${id} as PAID?`)) return;
    }
    const { ok, data } = await apiFetch(`/payments/${id}/reconcile`, { method: 'POST', body: JSON.stringify({ final_status: finalStatus, utr_ref: utr || null }) });
    showToast(data.message || data.detail, !ok);
    loadPayments();
    loadAnalytics();
    refreshCustomerOrders();
    loadThreadHistory(currentThreadId, true);
}

// ==================== COMPLAINTS & FOOD SAFETY ====================
async function loadComplaints() {
    const incEl = document.getElementById('foodSafetyList');
    const compEl = document.getElementById('complaintsList');
    const [cRes, iRes] = await Promise.all([apiFetch('/complaints'), apiFetch('/food-safety-incidents')]);
    if (!cRes.ok) { incEl.innerHTML = ''; compEl.innerHTML = emptyBox('fa-lock', escapeHtml(cRes.data.detail || 'Sign in as Manager or Admin.')); return; }

    const openInc = (iRes.data.incidents || []).filter(i => i.status === 'OPEN').length;
    updateNavBadge('navSafetyBadge', openInc);

    incEl.innerHTML = (iRes.data.incidents || []).map(inc => `
        <div class="op-card critical">
            <div class="op-top">
                <div><div class="op-title">🚨 Incident #${inc.incident_id}: ${escapeHtml(inc.incident_type)}</div><div class="op-sub">${escapeHtml(inc.item_name)} (×${inc.affected_qty}) • Order #${inc.order_id || 'N/A'}</div></div>
                ${statusBadge(inc.status)}
            </div>
            <div class="op-items">Batch Quarantined: <strong>${inc.batch_quarantined ? 'YES (Stopped Serving)' : 'NO'}</strong></div>
            <div class="muted-xs">${escapeHtml(inc.action_taken)}</div>
        </div>
    `).join('');

    compEl.innerHTML = (cRes.data.complaints || []).map(c => `
        <div class="op-card ${c.severity === 'CRITICAL' ? 'critical' : 'pending'}">
            <div class="op-top">
                <div><div class="op-title">Complaint #${c.complaint_id} • ${escapeHtml(c.category)}</div><div class="op-sub">Order #${c.order_id || 'N/A'} • ${escapeHtml(c.thread_id)}</div></div>
                <div style="display:flex;gap:5px;">${statusBadge(c.severity)} ${statusBadge(c.status)}</div>
            </div>
            <div class="op-items">${escapeHtml(c.description)}</div>
            <div class="muted-xs">Affected: ${escapeHtml(c.affected_item || 'Unspecified')} ×${c.affected_qty} (<strong>${money(c.affected_amount)}</strong>)</div>
            ${c.status !== 'RESOLVED' && c.status !== 'CLOSED_REJECTED' ? `
                <div class="op-actions">
                    <button class="btn btn-warning btn-sm" onclick="resolveComp(${c.complaint_id}, 'REPLACEMENT')">Replacement</button>
                    <button class="btn btn-success btn-sm" onclick="resolveComp(${c.complaint_id}, 'PARTIAL_REFUND')">Partial Refund</button>
                    <button class="btn btn-danger btn-sm" onclick="resolveComp(${c.complaint_id}, 'FULL_REFUND')">Full Refund</button>
                    <button class="btn btn-ghost btn-sm" onclick="resolveComp(${c.complaint_id}, 'REJECT')">Reject</button>
                </div>
            ` : `<div style="font-size:0.76rem;color:var(--emerald);">Resolved: ${escapeHtml(c.manager_decision)} by ${escapeHtml(c.resolved_by || '')}</div>`}
        </div>
    `).join('') || emptyBox('fa-shield-check', 'No customer complaints filed.');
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

// ==================== ADMIN & GRAPH ====================
async function renderDiagram() {
    const el = document.getElementById('mermaidDiagram');
    if (!window.mermaid || !el) return;
    const { ok, data } = await apiFetch('/diagram');
    if (!ok || !data.mermaid) return;
    try {
        el.removeAttribute('data-processed');
        el.textContent = data.mermaid;
        await mermaid.run({ nodes: [el] });
    } catch (_) {
        el.innerHTML = '<span style="color:var(--rose);">Diagram render failed.</span>';
    }
}

async function loadAdminData() {
    const [cRes, sRes, aRes] = await Promise.all([apiFetch('/customers'), apiFetch('/settings'), apiFetch('/audit-logs?limit=40')]);
    document.getElementById('customersBody').innerHTML = cRes.ok
        ? (cRes.data.customers || []).map(c => `<tr><td><strong>${escapeHtml(c.name)}</strong></td><td><code>${escapeHtml(c.external_ref)}</code></td><td>${c.order_count}</td><td>${money(c.total_spent)}</td></tr>`).join('') || `<tr><td colspan="4">${emptyBox('fa-users', 'No customers yet.')}</td></tr>`
        : `<tr><td colspan="4">${emptyBox('fa-lock', 'Manager/Admin login required.')}</td></tr>`;

    document.getElementById('settingsBody').innerHTML = sRes.ok
        ? Object.entries(sRes.data.settings || {}).map(([k, v]) => `<tr><td><code>${escapeHtml(k)}</code></td><td><strong>${escapeHtml(String(v))}</strong></td></tr>`).join('')
        : `<tr><td colspan="2">${emptyBox('fa-lock', 'Manager/Admin login required.')}</td></tr>`;

    document.getElementById('auditLogsBody').innerHTML = aRes.ok
        ? (aRes.data.logs || []).map(l => `<tr><td><strong>${escapeHtml(l.action)}</strong></td><td>${escapeHtml(l.entity_type)}#${escapeHtml(l.entity_id)}</td><td>${escapeHtml(l.actor)}</td><td>${statusBadge(l.actor_role)}</td><td class="muted-xs">${new Date(l.created_at).toLocaleString()}</td></tr>`).join('') || `<tr><td colspan="5">${emptyBox('fa-list', 'No audit logs yet.')}</td></tr>`
        : `<tr><td colspan="5">${emptyBox('fa-lock', 'Manager/Admin login required.')}</td></tr>`;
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
