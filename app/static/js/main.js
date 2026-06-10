(function () {
    const html = document.documentElement;
    const themeButton = document.getElementById("themeToggle");

    function applyThemeLabel() {
        if (!themeButton) return;
        const dark = html.classList.contains("dark");
        themeButton.textContent = dark ? "Light" : "Dark";
    }

    if (themeButton) {
        themeButton.addEventListener("click", () => {
            html.classList.toggle("dark");
            localStorage.setItem("nrh-theme", html.classList.contains("dark") ? "dark" : "light");
            applyThemeLabel();
        });
        applyThemeLabel();
    }

    const appShell = document.getElementById("appShell");
    if (appShell) {
        requestAnimationFrame(() => appShell.classList.add("ready"));
    }

    const revealTargets = Array.from(document.querySelectorAll(".o_view, .kanban-card, .o_alert"));
    revealTargets.forEach((node, index) => {
        node.classList.add("o_reveal_item");
        node.style.setProperty("--stagger-index", String(index % 10));
    });
    requestAnimationFrame(() => {
        revealTargets.forEach((node) => node.classList.add("in-view"));
    });

    const sidebar = document.getElementById("mainSidebar");
    const sidebarToggle = document.getElementById("sidebarToggle");
    const sidebarOverlay = document.getElementById("sidebarOverlay");

    function closeSidebar() {
        if (!sidebar || !sidebarOverlay) return;
        sidebar.classList.remove("open");
        sidebarOverlay.classList.remove("show");
    }

    function openSidebar() {
        if (!sidebar || !sidebarOverlay) return;
        sidebar.classList.add("open");
        sidebarOverlay.classList.add("show");
    }

    if (sidebarToggle && sidebar && sidebarOverlay) {
        sidebarToggle.addEventListener("click", () => {
            if (sidebar.classList.contains("open")) {
                closeSidebar();
            } else {
                openSidebar();
            }
        });

        sidebarOverlay.addEventListener("click", closeSidebar);

        sidebar.querySelectorAll("a").forEach((link) => {
            link.addEventListener("click", closeSidebar);
        });

        window.addEventListener("resize", () => {
            if (window.innerWidth > 1024) {
                closeSidebar();
            }
        });
    }
})();
