/**
 * Thin Alpine state shell for the prompt box.
 *
 * Owns the chip list (`repos`), the use-max toggle, and the open/close state
 * of the HTMX-driven repo/branch pickers. The list contents themselves are
 * server-rendered into `#repo-picker-list` / `#branch-picker-list` and attach
 * back into this component's state via `@click="setRepo(...)"` / `setBranch(...)`
 * — Alpine's MutationObserver picks those directives up when HTMX swaps them in.
 * Multi-repo additions keep the picker open. Successful repo results stay in the DOM
 * across opens, preserving search and pagination; a failed request makes reopening retry.
 *
 * Adding to a multi-repo field, a row toggles its repository on its default branch. The
 * Language/Topic filters live here and ride on every list and facets request as `hx-vals`;
 * the facets fragment loads on first open and after each filter change. A filtered list's
 * first page carries `data-select-all` ({total, candidates, matching_selected}), which drives
 * the Select all row without another request as the selection changes.
 */
document.addEventListener("alpine:init", () => {
    const NUMBER = new Intl.NumberFormat(document.documentElement?.lang || "en");

    Alpine.data("promptBox", ({
        initialRepos = [],
        initialUseMax = false,
        maxRepos = 1,
        uniqueRepos = false,
        showMain = true,
        repoPickerUrl = "",
        branchPickerTemplate = "",
        onChangeEvent = "",
    }) => ({
        repos: (initialRepos || []).map(r => ({ slug: r.repo_id, ref: r.ref || "" })),
        useMax: initialUseMax,
        maxRepos,
        uniqueRepos,
        showMain,
        repoPickerUrl,
        branchPickerTemplate,
        onChangeEvent,

        popover: null,
        editingIndex: null,
        repoLoading: false,
        _repoNeedsRefresh: true,
        branchLoading: false,
        branchAnchor: null,
        conflictIndex: null,
        _conflictTimer: null,
        _announceOpen: null,
        language: "",
        topic: "",
        filterMenu: null,
        filterFind: "",
        _filtersNeedRefresh: true,
        selectAllData: null,
        selectAllNote: "",
        _matchingSlugs: new Set(),

        init() {
            this._announceOpen = surfaceGroup.join(() => this.closePopover());
            this.$el.addEventListener("htmx:beforeRequest", (e) => {
                if (e.target === this.$refs.repoSearch) {
                    this.repoLoading = true;
                    this._repoNeedsRefresh = true;
                    this.applySelectAll(null);
                }
                if (e.target === this.$refs.branchSearch) this.branchLoading = true;
            });
            this.$el.addEventListener("htmx:afterSwap", (e) => {
                if (e.target === this.$refs.repoPickerList) {
                    this.repoLoading = false;
                    this._repoNeedsRefresh = false;
                    const raw = e.target.querySelector?.("[data-select-all]")?.dataset.selectAll;
                    this.applySelectAll(raw ? JSON.parse(raw) : null);
                }
                if (e.target === this.$refs.branchPickerList) this.branchLoading = false;
            });
            for (const event of ["htmx:sendError", "htmx:responseError"]) {
                this.$el.addEventListener(event, (e) => this._requestFailed(e.target));
            }
        },

        _requestFailed(target) {
            if (target === this.$refs.repoSearch) {
                this.repoLoading = false;
                this._repoNeedsRefresh = true;
                pickerError.showIn(this.$refs.repoPickerList);
            } else if (target === this.$refs.repoFilters) {
                this._filtersNeedRefresh = true;
            } else if (target === this.$refs.branchSearch) {
                this.branchLoading = false;
                pickerError.showIn(this.$refs.branchPickerList);
            } else if (target?.matches?.("[data-picker-sentinel]")) {
                // `intersect once` is already spent, so reopening the popover is the only retry.
                this._repoNeedsRefresh = true;
                target.replaceWith(pickerError.row(target));
            }
        },

        // Never trims ``repos``: the caller refuses a switch whose limits the current list doesn't fit.
        applyLimits({ maxRepos, uniqueRepos, showMain }) {
            this.maxRepos = maxRepos;
            this.uniqueRepos = uniqueRepos;
            this.showMain = showMain;
        },

        _emitChange() {
            if (!this.onChangeEvent) return;
            window.dispatchEvent(
                new CustomEvent(this.onChangeEvent, {
                    detail: { repos: this.repos.map((r) => ({ repo_id: r.slug, ref: r.ref || "" })) },
                }),
            );
        },

        destroy() {
            if (this._conflictTimer) clearTimeout(this._conflictTimer);
        },

        get conflictMessage() {
            const repo = this.conflictIndex === null ? null : this.repos[this.conflictIndex];
            if (!repo) return "";
            const label = repo.ref
                ? interpolate(gettext("%(repo)s on %(branch)s"), { repo: repo.slug, branch: repo.ref }, true)
                : repo.slug;
            return interpolate(gettext("Repository already in the list: %(label)s."), { label }, true);
        },

        get isAddingRepos() {
            return this.maxRepos > 1 && this.editingIndex === null;
        },

        isRepoSelected(slug) {
            return this.repos.some((repo) => repo.slug === slug);
        },

        selectionNote(slug, defaultBranch, defaultLabel) {
            const refs = this.repos.filter((repo) => repo.slug === slug).map((repo) => repo.ref || "");
            if (refs.every((ref) => (ref || defaultBranch) === defaultBranch)) return "";
            return refs.map((ref) => ref || defaultLabel).join(", ");
        },

        isRepoPressed(slug, defaultBranch) {
            return this.isAddingRepos ? this._defaultBranchEntry(slug, defaultBranch) !== -1 : this.isRepoSelected(slug);
        },

        canToggleRepo(slug, defaultBranch) {
            return this._defaultBranchEntry(slug, defaultBranch) !== -1 || this.canSelectRepo(slug, defaultBranch);
        },

        toggleRepo(slug, defaultBranch) {
            const index = this._defaultBranchEntry(slug, defaultBranch);
            if (index !== -1) {
                this.selectAllNote = "";
                this.remove(index);
                return;
            }
            const before = this.repos.length;
            this.setRepo(slug, defaultBranch);
            if (this.repos.length > before) this._matchingSlugs.add(slug);
        },

        _defaultBranchEntry(slug, defaultBranch) {
            if (!this.isAddingRepos) return -1;
            const ref = defaultBranch || "";
            return this._findConflict(slug, ref, null, ref);
        },

        toggleFilterMenu(key) {
            this.filterMenu = this.filterMenu === key ? null : key;
            if (this.filterMenu) this.filterFind = "";
        },

        pickFilter(key, value) {
            if (key !== "language" && key !== "topic") return;
            this[key] = value;
            this.filterMenu = null;
            this.$nextTick(() => {
                window.htmx.trigger(this.$refs.repoSearch, "refresh");
                window.htmx.trigger(this.$refs.repoFilters, "refresh");
            });
        },

        matchesFilterFind(name) {
            return name.toLowerCase().includes(this.filterFind.trim().toLowerCase());
        },

        applySelectAll(data) {
            this.selectAllData = data ? { total: data.total, candidates: data.candidates || [] } : null;
            this._matchingSlugs = new Set(data?.matching_selected || []);
            this.selectAllNote = "";
        },

        _unselectedMatches() {
            const selected = new Set(this.repos.map((repo) => repo.slug).filter((slug) => this._matchingSlugs.has(slug)));
            return Math.max(this.selectAllData.total - selected.size, 0);
        },

        _fill(template, values) {
            const shown = Object.fromEntries(Object.entries(values).map(([key, value]) => [key, NUMBER.format(value)]));
            return interpolate(template, shown, true);
        },

        get selectAllRow() {
            if (!this.isAddingRepos || !this.selectAllData?.total) return null;
            const total = this.selectAllData.total;
            const unselected = this._unselectedMatches();
            const free = this.maxRepos - this.repos.length;
            if (unselected === 0) {
                const label = ngettext("All %(total)s selected", "All %(total)s selected", total);
                return { label: this._fill(label, { total }), disabled: true };
            }
            if (free <= 0) return { label: gettext("Limit reached"), disabled: true };
            if (unselected <= free) {
                const label = ngettext("Select all %(total)s matching", "Select all %(total)s matching", total);
                return { label: this._fill(label, { total }), disabled: false };
            }
            const label = ngettext("Select first %(count)s of %(total)s", "Select first %(count)s of %(total)s", free);
            return { label: this._fill(label, { count: free, total: unselected }), disabled: false };
        },

        selectAllMatching() {
            const row = this.selectAllRow;
            if (!row || row.disabled) return;
            const unselected = this._unselectedMatches();
            let free = this.maxRepos - this.repos.length;
            let added = 0;
            for (const { slug, default_branch: defaultBranch } of this.selectAllData.candidates) {
                if (free <= 0) break;
                if (this.isRepoSelected(slug)) continue;
                this.repos.push({ slug, ref: defaultBranch || "" });
                this._matchingSlugs.add(slug);
                added += 1;
                free -= 1;
            }
            if (!added) return;
            const left = unselected - added;
            const note = ngettext("%(count)s matching didn't fit", "%(count)s matching didn't fit", left);
            this.selectAllNote = left > 0 ? this._fill(note, { count: left }) : "";
            this._emitChange();
            this.$nextTick(() => this.$refs.repoSearch?.focus({ preventScroll: true }));
        },

        canSelectRepo(slug, defaultBranch) {
            return (this.editingIndex !== null || this.repos.length < this.maxRepos) &&
                this._findConflict(slug, defaultBranch || "", this.editingIndex, defaultBranch || "") === -1;
        },

        openRepoPicker(index = null) {
            this.editingIndex = index;
            this.popover = "repo";
            this._announceOpen();
            this.$nextTick(() => {
                const input = this.$refs.repoSearch;
                if (!input) return;
                this._focusOnceShown(input);
                if (this._filtersNeedRefresh && this.$refs.repoFilters) {
                    this._filtersNeedRefresh = false;
                    window.htmx.trigger(this.$refs.repoFilters, "refresh");
                }
                if (!this._repoNeedsRefresh || this.repoLoading) return;
                this.repoLoading = true;
                window.htmx.trigger(input, "refresh");
            });
        },

        openBranchPicker(index, trigger = null) {
            const repo = this.repos[index];
            if (!repo) return;
            this.editingIndex = index;
            this.branchLoading = true;
            this.branchAnchor = trigger ? this._anchorUnder(trigger) : null;
            this.popover = "branch";
            this._announceOpen();
            // Slug goes into a <path:slug> Django converter that accepts '/', so we leave the
            // separator unencoded — nginx's default `allow_encoded_slashes off` would 404 on %2F.
            const url =
                this.branchPickerTemplate.replace("__SLUG__", repo.slug) +
                "?selected=" +
                encodeURIComponent(repo.ref || "");
            this.$nextTick(() => {
                const input = this.$refs.branchSearch;
                if (!input) return;
                input.setAttribute("hx-get", url);
                // HTMX caches parsed hx-* attributes at processing time — re-process so the
                // new URL is picked up instead of the `__SLUG__` placeholder.
                window.htmx.process(input);
                this._refresh(input);
                this._focusOnceShown(input);
            });
        },

        // x-show reveals a popover on the animation frame after $nextTick; a hidden input refuses focus.
        _focusOnceShown(input) {
            requestAnimationFrame(() => input.focus({ preventScroll: true }));
        },

        _anchorUnder(trigger) {
            const box = this.$root.getBoundingClientRect();
            const button = trigger.getBoundingClientRect();
            return { top: Math.round(button.bottom - box.top), right: Math.round(box.right - button.right) };
        },

        _refresh(input) {
            if (!input) return;
            input.value = "";
            window.htmx.trigger(input, "refresh");
        },

        escapeRepoPopover() {
            if (this.filterMenu) this.filterMenu = null;
            else this.closePopover();
        },

        closePopover() {
            this.popover = null;
            this.editingIndex = null;
        },

        setRepo(slug, defaultBranch) {
            const ref = defaultBranch || "";
            const conflict = this._findConflict(slug, ref, this.editingIndex, ref);
            if (conflict !== -1) {
                this._flagConflict(conflict);
                if (!this.isAddingRepos) this.closePopover();
                return;
            }
            if (this.editingIndex === null && this.repos.length >= this.maxRepos) return;
            const keepOpen = this.isAddingRepos;
            const entry = { slug, ref };
            if (this.editingIndex === null) this.repos.push(entry);
            else this.repos.splice(this.editingIndex, 1, entry);
            if (keepOpen) this.$nextTick(() => this.$refs.repoSearch?.focus({ preventScroll: true }));
            else this.closePopover();
            this._emitChange();
        },

        setBranch(ref) {
            if (this.editingIndex == null) return;
            const repo = this.repos[this.editingIndex];
            const conflict = this._findConflict(repo.slug, ref, this.editingIndex);
            if (conflict !== -1) {
                this._flagConflict(conflict);
                this.closePopover();
                return;
            }
            this.repos[this.editingIndex].ref = ref;
            this.closePopover();
            this._emitChange();
        },

        remove(index) {
            this.repos.splice(index, 1);
            if (this.conflictIndex !== null) {
                if (this.conflictIndex === index) this._clearConflict();
                else if (index < this.conflictIndex) this.conflictIndex -= 1;
            }
            if (this.editingIndex !== null) {
                if (this.editingIndex === index) this.closePopover();
                else if (index < this.editingIndex) this.editingIndex -= 1;
            }
            this._emitChange();
        },

        makeMain(index) {
            if (index <= 0 || index >= this.repos.length) return;
            const [entry] = this.repos.splice(index, 1);
            this.repos.unshift(entry);
            const shift = (current) => {
                if (current === index) return 0;
                return current < index ? current + 1 : current;
            };
            if (this.conflictIndex !== null) this.conflictIndex = shift(this.conflictIndex);
            if (this.editingIndex !== null) this.editingIndex = shift(this.editingIndex);
            this._emitChange();
        },

        _findConflict(slug, ref, skipIndex, defaultBranch = "") {
            if (this.uniqueRepos) return this.repos.findIndex((r, i) => i !== skipIndex && r.slug === slug);
            // Stored empty refs mean the default branch; repo rows tell us its actual name.
            return this.repos.findIndex(
                (r, i) => i !== skipIndex && r.slug === slug && (r.ref || defaultBranch) === (ref || defaultBranch),
            );
        },

        _flagConflict(index) {
            this.conflictIndex = index;
            if (this._conflictTimer) clearTimeout(this._conflictTimer);
            this._conflictTimer = setTimeout(() => this._clearConflict(), 3000);
        },

        _clearConflict() {
            this.conflictIndex = null;
            this._conflictTimer = null;
        },

        autosize(el) {
            el.style.height = "auto";
            el.style.height = el.scrollHeight + "px";
        },
    }));
});
