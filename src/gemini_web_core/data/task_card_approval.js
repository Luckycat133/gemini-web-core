async ({taskId, responseId}) => {
    const notMatched = {status: "not_matched"};
    if (typeof taskId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(taskId)
            || typeof responseId !== "string" || !/^r_[A-Za-z0-9_-]{1,128}$/.test(responseId)) {
        return notMatched;
    }

    const onTaskPage = () => location.origin === "https://gemini.google.com"
        && location.pathname === `/app/${taskId}`;
    const isVisible = (element) => {
        if (!element.isConnected || !element.getClientRects().length
                || element.closest('[hidden], [inert], [aria-hidden="true"]')) {
            return false;
        }
        const style = getComputedStyle(element);
        return style.visibility === "visible" && style.display !== "none" && style.opacity !== "0";
    };
    const isEnabled = (button) => isVisible(button) && !button.matches(':disabled, [aria-disabled="true"]');
    const responseSelector = `div#model-response-message-content${responseId}`;
    const cardSelector = "action-card remy-confirmation-card-v2, action-card";
    const buttonSelector = ".button-group button, gem-button button, button";
    const denyLabels = new Set([
        "deny", "do not allow", "don't allow", "cancel", "reject", "no", "decline", "skip", "stop",
        "不允许", "拒绝", "取消", "否", "不允許", "拒絕",
    ]);
    const preferredLabels = [
        "始终允许", "always allow", "一律允許",
        "在此对话中允许", "在此對話中允許", "allow in this conversation", "allow in this chat",
        "允许", "allow",
        "允许一次", "allow once",
        "确认", "confirm",
        "继续", "continue", "proceed",
        "批准", "approve",
        "同意", "accept", "agree",
        "确定", "ok", "yes", "是",
        "执行", "run", "submit", "提交", "authorize", "授权",
    ];

    function scrollToLatest() {
        const response = document.querySelector(responseSelector);
        if (response) {
            try {
                response.scrollIntoView({block: "center", inline: "nearest"});
            } catch (_) {}
            return;
        }
        try {
            window.scrollTo(0, document.body.scrollHeight);
        } catch (_) {}
        for (const scroller of document.querySelectorAll("infinite-scroller, main, [role='main'], .chat-history")) {
            if (scroller.scrollHeight > scroller.clientHeight) {
                scroller.scrollTop = scroller.scrollHeight;
            }
        }
    }

    function findApprovalButton() {
        const responses = document.querySelectorAll(responseSelector);
        if (responses.length !== 1) {
            return null;
        }
        const response = responses[0];
        if (!isVisible(response)) {
            try {
                response.scrollIntoView({block: "center", inline: "nearest"});
            } catch (_) {}
            if (!isVisible(response)) {
                return null;
            }
        }
        const cards = Array.from(response.querySelectorAll(cardSelector)).filter(
            (card) => Array.from(card.querySelectorAll(buttonSelector)).some(isEnabled),
        );
        if (!cards.length) {
            return null;
        }
        const targetCard = cards[cards.length - 1];
        try {
            targetCard.scrollIntoView({block: "center", inline: "nearest"});
        } catch (_) {}
        const buttons = Array.from(targetCard.querySelectorAll(buttonSelector)).filter(isEnabled);
        if (!buttons.length) {
            return null;
        }
        const candidates = buttons.filter((button) => {
            const label = (button.innerText || button.textContent || "").trim().toLowerCase().replace(/\s+/g, " ");
            return label && !denyLabels.has(label);
        });
        if (!candidates.length) {
            return null;
        }
        for (const target of preferredLabels) {
            const matched = candidates.find((button) => {
                const label = (button.innerText || button.textContent || "").trim().toLowerCase().replace(/\s+/g, " ");
                return label === target;
            });
            if (matched) {
                return matched;
            }
        }
        const primary = candidates.find((button) => button.closest("gem-button.primary-button, .primary-button"));
        return primary || candidates[0];
    }

    const deadline = performance.now() + 15000;
    let attempts = 0;
    while (onTaskPage()) {
        const approve = findApprovalButton();
        if (approve) {
            approve.click();
            await new Promise((resolve) => setTimeout(resolve, 1000));
            return {status: "activated"};
        }
        if (attempts % 5 === 0) {
            scrollToLatest();
        }
        attempts += 1;
        if (performance.now() >= deadline) {
            break;
        }
        await new Promise((resolve) => setTimeout(resolve, 150));
    }
    return notMatched;
}
