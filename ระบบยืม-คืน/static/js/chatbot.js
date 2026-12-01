// Smart Floating Chatbot Widget Controller (น้องพัสดุ AI)

document.addEventListener('DOMContentLoaded', () => {
    const widget = document.getElementById('chatbotWidget');
    const toggleBtn = document.getElementById('chatbotToggleBtn');
    const closeBtn = document.getElementById('chatbotCloseBtn');
    const clearBtn = document.getElementById('chatbotClearBtn');
    const windowEl = document.getElementById('chatbotWindow');
    const messagesEl = document.getElementById('chatbotMessages');
    const form = document.getElementById('chatbotForm');
    const inputEl = document.getElementById('chatbotInput');
    const suggestionBtns = document.querySelectorAll('.chatbot-chip');

    if (!widget || !toggleBtn || !windowEl || !messagesEl || !form || !inputEl) {
        return;
    }

    const STORAGE_KEY = 'nonghan_chatbot_history_v1';
    const OPEN_KEY = 'nonghan_chatbot_open_v1';

    let chatHistory = [];
    let isSending = false;

    function escapeHtml(str) {
        return String(str)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function formatBotMarkdown(text) {
        let safe = escapeHtml(text);
        // Bold **text**
        safe = safe.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>');
        // Inline code `code`
        safe = safe.replace(/`([^`]+)`/g, '<code>$1</code>');
        // Italic *text*
        safe = safe.replace(/\*([^*\n]+)\*/g, '<em>$1</em>');
        // Line breaks
        safe = safe.replace(/\n/g, '<br>');
        return safe;
    }

    function saveHistory() {
        try {
            sessionStorage.setItem(STORAGE_KEY, JSON.stringify(chatHistory.slice(-20)));
        } catch (e) {
            // Ignore storage quota issues
        }
    }

    function scrollToBottom() {
        messagesEl.scrollTop = messagesEl.scrollHeight;
    }

    function appendMessageBubble(role, text, actions = [], persist = true) {
        const msgRow = document.createElement('div');
        msgRow.className = `chatbot-msg chatbot-msg-${role}`;

        const bubble = document.createElement('div');
        bubble.className = 'chatbot-bubble';

        if (role === 'bot') {
            bubble.innerHTML = formatBotMarkdown(text);
        } else {
            bubble.textContent = text;
        }

        msgRow.appendChild(bubble);

        if (role === 'bot' && Array.isArray(actions) && actions.length > 0) {
            const actionWrap = document.createElement('div');
            actionWrap.className = 'chatbot-actions';
            actions.forEach(act => {
                if (act && act.label && act.url) {
                    const link = document.createElement('a');
                    link.href = act.url;
                    link.className = 'chatbot-action-btn';
                    link.textContent = act.label;
                    actionWrap.appendChild(link);
                }
            });
            msgRow.appendChild(actionWrap);
        }

        messagesEl.appendChild(msgRow);
        scrollToBottom();

        if (persist) {
            chatHistory.push({ role, text, actions });
            saveHistory();
        }
    }

    function showWelcomeMessage() {
        const userName = widget.getAttribute('data-user-name') || '';
        const greeting = userName
            ? `สวัสดีครับคุณ **${userName}** 👋`
            : 'สวัสดีครับ 👋';

        const welcomeText =
            `${greeting}\n` +
            `ผมคือ **น้องพัสดุ** ผู้ช่วยอัจฉริยะประจำระบบยืม-คืน วิทยาลัยการอาชีพหนองหาน\n\n` +
            `ถามได้เลยนะครับ เช่น:\n` +
            `• 🔍 *"ตอนนี้มีมัลติมิเตอร์ว่างกี่ตัว?"*\n` +
            `• 📍 *"โปรเจกเตอร์อยู่ที่ห้องไหน?"*\n` +
            `• 📋 *"ตอนนี้ผมยืมอะไรอยู่บ้าง คืนวันไหน?"*\n` +
            `• 📖 *"คืนช้ามีค่าปรับเท่าไหร่? / ห้องพัสดุเปิดกี่โมง?"*`;

        appendMessageBubble('bot', welcomeText, [], false);
    }

    function loadHistory() {
        messagesEl.innerHTML = '';
        showWelcomeMessage();
        try {
            const saved = JSON.parse(sessionStorage.getItem(STORAGE_KEY) || '[]');
            if (Array.isArray(saved) && saved.length > 0) {
                chatHistory = saved;
                saved.forEach(item => {
                    appendMessageBubble(item.role, item.text, item.actions || [], false);
                });
            }
        } catch (e) {
            chatHistory = [];
        }
    }

    function showTypingIndicator() {
        const row = document.createElement('div');
        row.className = 'chatbot-msg chatbot-msg-bot chatbot-typing-row';
        row.id = 'chatbotTyping';
        row.innerHTML = `
            <div class="chatbot-bubble chatbot-typing">
                <span></span><span></span><span></span>
            </div>
        `;
        messagesEl.appendChild(row);
        scrollToBottom();
    }

    function removeTypingIndicator() {
        const el = document.getElementById('chatbotTyping');
        if (el) el.remove();
    }

    function setOpen(open) {
        if (open) {
            widget.classList.add('is-open');
            windowEl.setAttribute('aria-hidden', 'false');
            toggleBtn.setAttribute('aria-expanded', 'true');
            setTimeout(() => {
                scrollToBottom();
                if (window.innerWidth > 768) {
                    inputEl.focus();
                }
            }, 150);
        } else {
            widget.classList.remove('is-open');
            windowEl.setAttribute('aria-hidden', 'true');
            toggleBtn.setAttribute('aria-expanded', 'false');
        }
        try {
            sessionStorage.setItem(OPEN_KEY, open ? '1' : '0');
        } catch (e) {
            // Ignore
        }
    }

    async function sendMessage(text) {
        const trimmed = (text || '').trim();
        if (!trimmed || isSending) return;

        isSending = true;
        inputEl.value = '';
        appendMessageBubble('user', trimmed, [], true);
        showTypingIndicator();

        try {
            const response = await fetch('/api/chatbot', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-Requested-With': 'XMLHttpRequest'
                },
                body: JSON.stringify({
                    message: trimmed,
                    history: chatHistory.slice(-8)
                })
            });

            removeTypingIndicator();

            if (!response.ok) {
                throw new Error(`HTTP ${response.status}`);
            }

            const data = await response.json();
            appendMessageBubble('bot', data.reply || 'ขออภัยครับ ไม่สามารถประมวลผลได้ในขณะนี้', data.actions || [], true);
        } catch (err) {
            removeTypingIndicator();
            appendMessageBubble(
                'bot',
                '⚠️ ขออภัยครับ เกิดข้อผิดพลาดในการเชื่อมต่อกับเซิร์ฟเวอร์ กรุณาลองใหม่อีกครั้ง',
                [],
                false
            );
        } finally {
            isSending = false;
            if (window.innerWidth > 768) {
                inputEl.focus();
            }
        }
    }

    toggleBtn.addEventListener('click', () => {
        setOpen(!widget.classList.contains('is-open'));
    });

    if (closeBtn) {
        closeBtn.addEventListener('click', () => setOpen(false));
    }

    if (clearBtn) {
        clearBtn.addEventListener('click', () => {
            chatHistory = [];
            try {
                sessionStorage.removeItem(STORAGE_KEY);
            } catch (e) {
                // Ignore
            }
            messagesEl.innerHTML = '';
            showWelcomeMessage();
        });
    }

    form.addEventListener('submit', (e) => {
        e.preventDefault();
        sendMessage(inputEl.value);
    });

    suggestionBtns.forEach(btn => {
        btn.addEventListener('click', () => {
            const q = btn.getAttribute('data-question') || btn.textContent;
            if (!widget.classList.contains('is-open')) {
                setOpen(true);
            }
            sendMessage(q);
        });
    });

    // Initialize
    loadHistory();
    try {
        if (sessionStorage.getItem(OPEN_KEY) === '1') {
            setOpen(true);
        }
    } catch (e) {
        // Ignore
    }
});
