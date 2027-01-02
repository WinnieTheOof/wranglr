CC ?= cc
PREFIX ?= /usr/local
CFLAGS ?= -O2 -g
DEPS = ncursesw json-c glib-2.0
SOURCES = linux/main.c linux/input.c linux/view.c
LIBDIR = $(DESTDIR)$(PREFIX)/lib/wranglr

.PHONY: all install test
all: build/wranglr

build/wranglr: $(SOURCES) linux/ui.h Makefile
	@pkg-config --exists $(DEPS) || { echo "Install base-devel pkgconf ncurses json-c glib2 python" >&2; exit 1; }
	@mkdir -p build
	$(CC) -std=c17 -D_GNU_SOURCE -Wall -Wextra -Wformat=2 $(CPPFLAGS) $(CFLAGS) \
	    $$(pkg-config --cflags $(DEPS)) $(SOURCES) $(LDFLAGS) -o $@ $$(pkg-config --libs $(DEPS))

install: build/wranglr
	install -Dm755 build/wranglr $(LIBDIR)/linux/wranglr
	install -Dm644 linux/bridge.py $(LIBDIR)/linux/bridge.py
	install -d $(LIBDIR)/wranglr $(DESTDIR)$(PREFIX)/bin
	install -m644 $(addprefix wranglr/,__init__.py __main__.py acp.py activity.py auth.py checkpoints.py control.py diffview.py economics.py engine.py herdr.py journal.py local_models.py openai_http.py projects.py providers.py repo_config.py rpc.py sessions.py specialists.py state.py tailnet.py usage.py worktrees.py) $(LIBDIR)/wranglr/
	install -Dm644 wranglr/skills/brief-replies/SKILL.md $(LIBDIR)/wranglr/skills/brief-replies/SKILL.md
	ln -sfn ../lib/wranglr/linux/wranglr $(DESTDIR)$(PREFIX)/bin/wranglr

test: build/wranglr
	python3 -m unittest tests.test_engine tests.test_providers tests.test_rpc tests.test_sessions tests.test_hierarchy tests.test_projects tests.test_cli \
	    tests.test_diffview tests.test_economics tests.test_specialists tests.test_repo_config tests.test_checkpoints_and_worktrees tests.test_tailnet tests.test_local_models tests.test_vim tests.test_workflow.WorkflowEngineTests \
	    tests.test_usage.UsageTests tests.test_usage.RoutingTests \
	    tests.test_todos.ProjectStateTests tests.test_worktrees tests.test_herdr
	python3 linux/smoke.py ./build/wranglr
