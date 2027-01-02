#include "ui.h"
#include <errno.h>
#include <sys/wait.h>
#include <unistd.h>

void field_set(Editor *e, const char *s) {
    g_string_assign(e->text, s);
    e->pos = e->text->len;
}

static size_t previous(Editor *e) {
    char *start = e->text->str;
    return e->pos ? (size_t)(g_utf8_find_prev_char(start, start+e->pos)-start) : 0;
}

static size_t next(Editor *e) {
    char *start = e->text->str;
    return e->pos < e->text->len ? (size_t)(g_utf8_next_char(start+e->pos)-start) : e->pos;
}

static void insert(Editor *e, wint_t key) {
    if (e->text->len >= 128*1024 || (key != '\n' && !g_unichar_isprint(key))) return;
    char bytes[8];
    int n = g_unichar_to_utf8(key,bytes);
    g_string_insert_len(e->text,e->pos,bytes,n);
    e->pos += n;
}

static bool clipboard_command(const char *const *argv, const char *input,
                              gchar **output) {
    GError *error = NULL;
    GPid pid = 0;
    gint input_fd = -1, output_fd = -1;
    gint status = 0;
    GSpawnFlags flags = G_SPAWN_SEARCH_PATH | G_SPAWN_STDERR_TO_DEV_NULL |
                        G_SPAWN_DO_NOT_REAP_CHILD;
    if (!g_spawn_async_with_pipes(NULL, (gchar **)argv, NULL, flags, NULL, NULL,
                                  &pid, &input_fd, &output_fd, NULL, &error)) {
        g_clear_error(&error);
        return false;
    }
    bool ok = true;
    if (input) {
        const char *p = input;
        size_t remaining = strlen(input);
        while (remaining) {
            ssize_t n = write(input_fd, p, remaining);
            if (n < 0 && errno == EINTR) continue;
            if (n <= 0) { ok = false; break; }
            p += n;
            remaining -= (size_t)n;
        }
    }
    close(input_fd);
    if (output) {
        GString *buffer = g_string_sized_new(4096);
        char chunk[4096];
        for (;;) {
            ssize_t n = read(output_fd, chunk, sizeof chunk);
            if (n < 0 && errno == EINTR) continue;
            if (n < 0) { ok = false; break; }
            if (n == 0) break;
            if (buffer->len < 256 * 1024) {
                gsize keep = MIN((gsize)n, 256 * 1024 - buffer->len);
                g_string_append_len(buffer, chunk, keep);
            }
        }
        *output = g_string_free(buffer, FALSE);
    } else {
        close(output_fd);
    }
    int waited;
    do { waited = waitpid(pid, &status, 0); } while (waited < 0 && errno == EINTR);
    g_spawn_close_pid(pid);
    if (waited < 0 || !g_spawn_check_wait_status(status, &error)) ok = false;
    g_clear_error(&error);
    if (!ok && output) g_clear_pointer(output, g_free);
    return ok;
}

static void copy_editor(App *a, Editor *e) {
    static const char *const wl[] = {"wl-copy", "--type", "text/plain;charset=utf-8", NULL};
    static const char *const xc[] = {"xclip", "-selection", "clipboard", NULL};
    static const char *const xs[] = {"xsel", "--clipboard", "--input", NULL};
    if (!clipboard_command(wl, e->text->str, NULL) &&
        !clipboard_command(xc, e->text->str, NULL) &&
        !clipboard_command(xs, e->text->str, NULL))
        notice(a, "Clipboard unavailable · install wl-clipboard, xclip or xsel");
}

static void paste_editor(App *a, Editor *e) {
    static const char *const wl[] = {"wl-paste", "--no-newline", NULL};
    static const char *const xc[] = {"xclip", "-selection", "clipboard", "-o", NULL};
    static const char *const xs[] = {"xsel", "--clipboard", "--output", NULL};
    gchar *text = NULL;
    if (!clipboard_command(wl, NULL, &text) &&
        !clipboard_command(xc, NULL, &text) &&
        !clipboard_command(xs, NULL, &text)) {
        g_free(text);
        notice(a, "Clipboard unavailable · install wl-clipboard, xclip or xsel");
        return;
    }
    const gchar *p = text ? text : "";
    while (*p && e->text->len < 128 * 1024) {
        gunichar ch = g_utf8_get_char_validated(p, -1);
        if (ch == (gunichar)-1 || ch == (gunichar)-2) {
            ++p;
            continue;
        }
        const gchar *next = g_utf8_next_char(p);
        if (ch == '\r') {
            if (*next == '\n') ++next;
            ch = '\n';
        } else if (ch == '\t') {
            ch = ' ';
        }
        insert(e, ch);
        p = next;
    }
    g_free(text);
}

typedef struct { size_t start, end; } WrapRow;

static void move_vertical(Editor *e, int delta, int width) {
    const char *base = e->text->str, *s = base;
    g_autoptr(GArray) rows = g_array_new(FALSE, FALSE, sizeof(WrapRow));
    int row = 0, col = 0, cur_row = 0, cur_col = 0;
    size_t row_start = 0;
    for (;;) {
        int n = *s ? wcwidth(g_utf8_get_char(s)) : 0;
        if (n < 0) n = 0;
        if (width > 0 && (col >= width || col + n > width)) {
            WrapRow wr = { row_start, (size_t)(s - base) };
            g_array_append_val(rows, wr);
            row_start = (size_t)(s - base);
            ++row; col = 0;
        }
        if ((size_t)(s - base) == e->pos) { cur_row = row; cur_col = col; }
        if (!*s) break;
        if (*s == '\n') {
            WrapRow wr = { row_start, (size_t)(s - base) };
            g_array_append_val(rows, wr);
            row_start = (size_t)(s - base + 1);
            ++row; col = 0;
        } else col += n;
        s = g_utf8_next_char(s);
    }
    WrapRow last = { row_start, (size_t)(s - base) };
    g_array_append_val(rows, last);
    int target = cur_row + delta;
    if (target < 0 || target >= (int)rows->len) return;
    WrapRow tr = g_array_index(rows, WrapRow, target);
    size_t limit = tr.end;
    if (limit < e->text->len && base[limit] != '\n' && limit > tr.start)
        limit = (size_t)(g_utf8_find_prev_char(base, base + limit) - base);
    const char *p = base + tr.start;
    int c = 0;
    while ((size_t)(p - base) < limit) {
        int n = wcwidth(g_utf8_get_char(p));
        if (n < 0) n = 0;
        if (c + n > cur_col) break;
        c += n;
        p = g_utf8_next_char(p);
    }
    e->pos = (size_t)(p - base);
}

static void edit(Editor *e, int k) {
    size_t before = e->pos;
    switch (k) {
    case KEY_LEFT: e->pos = previous(e); break;
    case KEY_RIGHT: e->pos = next(e); break;
    case KEY_HOME: case 1: e->pos = 0; break;
    case KEY_END: case 5: e->pos = e->text->len; break;
    case KEY_BACKSPACE: case 127: case 8:
        e->pos = previous(e);
        g_string_erase(e->text,e->pos,before-e->pos);
        break;
    case KEY_DC: g_string_erase(e->text,e->pos,next(e)-e->pos); break;
    case 11: g_string_truncate(e->text,e->pos); break;
    case 21: g_string_erase(e->text,0,e->pos); e->pos = 0; break;
    case 23:
        while (e->pos && g_unichar_isspace(g_utf8_get_char(e->text->str+previous(e)))) e->pos = previous(e);
        while (e->pos && !g_unichar_isspace(g_utf8_get_char(e->text->str+previous(e)))) e->pos = previous(e);
        g_string_erase(e->text,e->pos,before-e->pos);
        break;
    default: if (k < 127) insert(e,k);
    }
}

static Json *detail(App *a, int index, int *total) {
    Json *jobs = get(at(turns(a),a->turn),"jobs"), *found = NULL;
    int pos = 0;
    for (int i=0; i<count(jobs); ++i) {
        Json *job = at(jobs,i), *children = get(job,"children");
        if (pos++ == index) found = job;
        for (int j=0; j<count(children); ++j)
            if (pos++ == index) found = at(children,j);
    }
    if (total) *total = pos;
    return found;
}

Json *detail_job(App *a) { return detail(a,a->node,NULL); }

static Editor *active_editor(App *a) {
    if (a->dialog == ADD_GLOBAL_TODO || a->dialog == EDIT_GLOBAL_TODO ||
        a->dialog == ADD_PROJECT_TODO || a->dialog == EDIT_PROJECT_TODO) return &a->field;
    if (a->dialog == OPEN || a->dialog == SWITCH || a->dialog == PALETTE ||
        (a->dialog == DETAILS && eq(str(detail_job(a),"role"),"lead")
        && !num(a->state,"asking"))) return &a->field;
    if (a->focus == CHAT && !a->dialog && !a->sending) return draft(a);
    return NULL;
}

void filter_commands(App *a) {
    Json *cmds = a->commands;
    g_autofree char *query = g_utf8_casefold(a->field.text->str,-1);
    const char *q = query;
    while (*q == '/' || *q == ' ') ++q;
    g_array_set_size(a->palette_rows,0);
    a->choice = 0;
    for (int i=0; i<count(cmds); ++i) {
        Json *c = at(cmds,i);
        g_autofree char *joined = g_strconcat(str(c,"cmd")," ",str(c,"usage")," ",str(c,"summary"),NULL);
        g_autofree char *hay = g_utf8_casefold(joined,-1);
        if (!*q || strstr(hay,q)) g_array_append_val(a->palette_rows,i);
    }
}

void filter_projects(App *a) {
    Json *projects = get(a->state,"projects");
    g_autofree char *query = g_utf8_casefold(a->field.text->str,-1);
    g_auto(GStrv) words = g_strsplit_set(query," \t\n",-1);
    g_array_set_size(a->switch_rows,0);
    a->choice = 0;
    for (int i=0; i<count(projects); ++i) {
        g_autofree char *path = g_utf8_casefold(str(at(projects,i),"path"),-1);
        bool match = true;
        for (int j=0; words[j] && match; ++j) {
            const char *pos = path;
            for (const char *s=words[j]; *s; s=g_utf8_next_char(s)) {
                pos = g_utf8_strchr(pos,-1,g_utf8_get_char(s));
                if (!pos) { match = false; break; }
                pos = g_utf8_next_char(pos);
            }
        }
        if (match) {
            if (!*query && i == a->selected) a->choice = a->switch_rows->len;
            g_array_append_val(a->switch_rows,i);
        }
    }
}

static void search(App *a) {
    a->choice = 0;
    a->pending_open = false;
    g_clear_pointer(&a->picker_error,g_free);
    g_clear_pointer(&a->matches,json_object_put);
    command(a,"search",a->field.text->str,++a->search_seq);
}

void open_project(App *a) {
    // Enter can arrive in the same input burst as the last query edit.
    a->pending_open = !a->matches;
    if (a->pending_open) return;
    Json *match = at(a->matches,a->choice);
    if (match && num(match,"create")) {
        g_free(a->create_path);
        g_free(a->create_display);
        a->create_path = g_strdup(str(match,"path"));
        a->create_display = g_strdup(str(match,"display"));
        a->dialog = CREATE_PROJECT;
        a->choice = 0;
        return;
    }
    command(a,"open",match ? str(match,"path") : a->field.text->str,a->search_seq);
}

static void show(App *a, Dialog dialog) {
    a->ctrl_t_chord = false;
    if (a->dialog == PANEL) g_clear_pointer(&a->panel,json_object_put);
    if (a->dialog == OPEN || a->dialog == CREATE_PROJECT) {
        g_clear_pointer(&a->matches,json_object_put);
        g_clear_pointer(&a->picker_error,g_free);
        g_clear_pointer(&a->create_path,g_free);
        g_clear_pointer(&a->create_display,g_free);
        a->pending_open = false;
    }
    a->dialog = dialog;
    a->choice = a->detail_scroll = 0;
    field_set(&a->field,"");
    if (dialog == EDIT_GLOBAL_TODO) field_set(&a->field,str(at(global_todos(a),a->project_row),"text"));
    if (dialog == EDIT_PROJECT_TODO) field_set(&a->field,str(at(todos(a),a->project_todo_row),"text"));
    if (dialog == ADD_PROJECT_TODO) a->show_project_todos = true;
    if (dialog == OPEN) search(a);
    if (dialog == SWITCH) filter_projects(a);
    if (dialog == PALETTE) filter_commands(a);
    if (dialog == LEAD)
        for (guint i=0; i<a->providers->len; ++i)
            if (eq(str(provider(a,i),"key"),str(a->state,"lead"))) a->choice = i;
    if (dialog == ALLOW_KEY)
        a->choice = allow_key_index(str(a->state,"allow_key"));
}

static void toggle_project_todos(App *a) {
    a->show_project_todos = !a->show_project_todos;
    if (a->show_project_todos) {
        a->project_todo_row = CLAMP(a->project_todo_row,0,MAX(0,count(todos(a))-1));
        a->focus = PROJECT_TODOS;
    } else if (a->focus == PROJECT_TODOS) {
        a->focus = CHAT;
    }
}

static void draft_today_helper(App *a, int selected_idx) {
    Json *items = global_todos(a);
    int n = count(items);
    GString *prompt = g_string_new(NULL);
    if (selected_idx >= 0 && selected_idx < n) {
        Json *sel = at(items,selected_idx);
        g_string_append_printf(prompt,"Help me tackle this Today item:\n- %s",str(sel,"text"));
        bool other = false;
        for (int i=0; i<n; ++i) {
            if (i == selected_idx) continue;
            Json *it = at(items,i);
            if (num(it,"done")) continue;
            if (!other) {
                g_string_append(prompt,"\n\nOther open Today items:");
                other = true;
            }
            g_string_append_printf(prompt,"\n- %s",str(it,"text"));
        }
        g_string_append(prompt,"\n\nSuggest concrete next steps and help me make progress.");
    } else {
        int open = 0;
        for (int i=0; i<n; ++i) {
            Json *it = at(items,i);
            if (num(it,"done")) continue;
            if (!open) g_string_append(prompt,"Help me plan and tackle my Today list:");
            g_string_append_printf(prompt,"\n- %s",str(it,"text"));
            ++open;
        }
        if (open) {
            g_string_append(prompt,"\n\nPrioritize these, suggest concrete next steps, and help me get started.");
        } else {
            g_string_assign(prompt,"Help me plan my Today list and decide the highest-priority next steps.");
        }
    }
    Editor *e = draft(a);
    if (e->text->len) {
        g_string_append(e->text,"\n\n");
        g_string_append(e->text,prompt->str);
        e->pos = e->text->len;
    } else {
        field_set(e,prompt->str);
    }
    g_string_free(prompt,TRUE);
    a->dialog = NONE;
    a->focus = CHAT;
    notice(a,"Drafted Today helper prompt · Enter to send");
}

static void cycle_focus(App *a, int delta) {
    Column order[4];
    int n = 0;
    order[n++] = PROJECTS;
    order[n++] = CHAT;
    if (a->show_project_todos) order[n++] = PROJECT_TODOS;
    order[n++] = SWARM;
    int idx = 0;
    for (int i=0; i<n; ++i) if (order[i] == a->focus) { idx = i; break; }
    a->focus = order[(idx + n + delta) % n];
    if (a->focus == PROJECTS) a->project_row = initial_row(a);
    if (a->focus == PROJECT_TODOS)
        a->project_todo_row = CLAMP(a->project_todo_row,0,MAX(0,count(todos(a))-1));
}

static void inspect(App *a, int turn, int node) {
    if (turn < 0) { notice(a,"Send a message to start a swarm."); return; }
    a->turn = turn;
    a->node = node;
    show(a,DETAILS);
}

int options(App *a) {
    switch (a->dialog) {
    case OPEN: return count(a->matches);
    case SWITCH: return a->switch_rows->len+1;
    case PALETTE: return a->palette_rows->len;
    case LEAD: return a->providers->len;
    case SETTINGS: return 10;
    case ALLOW_KEY: return ALLOW_KEY_COUNT;
    case DELETE_GLOBAL_TODO: case DELETE_PROJECT_TODO: case REMOVE_PROJECT: return 2;
    case CREATE_PROJECT: return 3;
    case QUEUE: return count(queue_items(a));
    case POLICY: return 3+a->providers->len;
    default: return 0;
    }
}

static void select_project(App *a, int i) {
    Json *p = at(get(a->state,"projects"),i);
    command(a,"select",p ? str(p,"path") : NULL,i);
    a->focus = CHAT;
    show(a,NONE);
}

const char *policies[] = {"ask","off","auto"};
const char *allow_keys[] = {"enter","space","y","a","ctrl+y"};
const char *allow_key_labels[] = {"Enter","Space","y","a","Ctrl+Y"};
const char *allow_key_hints[] = {"Enter","Space","y","a","^Y"};
const char *allow_key_notes[] = {
    "Enter    Fast default · press Enter to approve",
    "Space    Approve with the Space bar",
    "y        Single-key approve (y)",
    "a        Single-key approve (a)",
    "Ctrl+Y   Chorded · avoids accidental typing approvals",
};

int allow_key_index(const char *key) {
    if (key && *key)
        for (int i=0; i<ALLOW_KEY_COUNT; ++i)
            if (eq(allow_keys[i], key)) return i;
    return 0;
}

static bool matches_allow_key(const char *key, int k) {
    switch (allow_key_index(key)) {
    case 0: return k == '\r';
    case 1: return k == ' ';
    case 2: return k == 'y' || k == 'Y';
    case 3: return k == 'a' || k == 'A';
    case 4: return k == 25;
    default: return k == '\r';
    }
}

static void choose(App *a) {
    int i = a->choice;
    switch (a->dialog) {
    case ADD_GLOBAL_TODO: case EDIT_GLOBAL_TODO: {
        g_autofree char *value=g_strdup(a->field.text->str);
        if (!*g_strstrip(value)) { notice(a,"Enter a to-do."); return; }
        bool add=a->dialog==ADD_GLOBAL_TODO;
        if (add) a->project_row=count(global_todos(a));
        command(a,add?"global_todo.add":"global_todo.edit",value,a->project_row);
        if (!showing(a,PROJECTS)) notice(a,"Saved to Today · F2 to view");
        break;
    }
    case DELETE_GLOBAL_TODO:
        if (i==1) command(a,"global_todo.delete",NULL,a->project_row);
        break;
    case ADD_PROJECT_TODO: case EDIT_PROJECT_TODO: {
        g_autofree char *value=g_strdup(a->field.text->str);
        if (!*g_strstrip(value)) { notice(a,"Enter a to-do."); return; }
        bool add=a->dialog==ADD_PROJECT_TODO;
        a->show_project_todos = true;
        if (add) a->project_todo_row=count(todos(a));
        command(a,add?"todo.add":"todo.edit",value,a->project_todo_row);
        break;
    }
    case DELETE_PROJECT_TODO:
        if (i==1) command(a,"todo.delete",NULL,a->project_todo_row);
        break;
    case REMOVE_PROJECT:
        if (i==1) command(a,"remove_project",NULL,a->project_row-count(global_todos(a)));
        break;
    case QUEUE:
        if (!count(queue_items(a))) return;
        if (num(current(a),"active")) {
            notice(a,"Waiting for the current turn to finish.");
            return;
        }
        command(a,"queue.run",NULL,0);
        break;
    case OPEN: open_project(a); return;
    case CREATE_PROJECT:
        if (i == 0 || i == 1) {
            command(a,"create",a->create_path,i == 0 ? 1 : 0);
            return;
        }
        a->dialog = OPEN;
        a->choice = CLAMP(a->choice, 0, MAX(0, count(a->matches)-1));
        return;
    case SWITCH:
        if (i == options(a)-1) show(a,OPEN);
        else select_project(a,switch_index(a,i));
        return;
    case PALETTE:
        if (i >= 0 && i < (int)a->palette_rows->len) {
            Json *c = at(a->commands, palette_index(a, i));
            const char *cmd = str(c, "cmd");
            bool needs_arg = num(c, "arg");
            show(a, NONE);
            a->focus = CHAT;
            if (!needs_arg) {
                command(a, "send", cmd, 0);
            } else {
                g_autofree char *filled = g_strconcat(cmd, " ", NULL);
                field_set(draft(a), filled);
            }
        }
        return;
    case LEAD: command(a,"lead",str(provider(a,i),"key"),0); break;
    case SETTINGS:
        if (i == 0) show(a,POLICY);
        if (i == 1) command(a,"xp",NULL,0);
        if (i == 2) show(a,SKILL);
        if (i == 3) { command(a,"refresh",NULL,0); show(a,NONE); }
        if (i == 4) command(a,"isolate",NULL,0);
        if (i == 5) command(a,"sessions",NULL,0);
        if (i == 6) command(a,"review",NULL,0);
        if (i == 7) { command(a,"diff",NULL,0); show(a,NONE); }
        if (i == 8) command(a,"permissions",NULL,0);
        if (i == 9) show(a,ALLOW_KEY);
        return;
    case ALLOW_KEY:
        command(a,"allow_key",allow_keys[i],0);
        break;
    case POLICY: {
        g_autofree char *target = g_strconcat("to:",str(provider(a,i-3),"key"),NULL);
        command(a,"policy",i < 3 ? policies[i] : target,0);
        break;
    }
    case DETAILS:
        if (active_editor(a) && a->field.text->len) {
            command(a,"ask",a->field.text->str,a->node);
            field_set(&a->field,"");
            a->detail_scroll = 0;
        }
        return;
    default: break;
    }
    show(a,NONE);
}

static void slot(App *a, int idx, int delta) {
    Json *p = provider(a,idx);
    int slots = num(p,"slots");
    if (p) command(a,"slot",str(p,"key"),delta ? slots+delta : !slots);
}

static void fold(App *a, int idx, int mode) {
    Branch b = branch(a,idx);
    if ((mode == 1 && b.expanded) || (mode == -1 && !b.expanded)) return;
    void *key = GINT_TO_POINTER(b.index+1);
    if (!g_hash_table_remove(a->folds,key)) g_hash_table_add(a->folds,key);
    rebuild(a);
}

static void send_prompt(App *a) {
    if (a->sending) return;
    bool nonspace = false;
    for (const char *s = draft(a)->text->str; *s; s = g_utf8_next_char(s))
        if (!g_unichar_isspace(g_utf8_get_char(s))) { nonspace = true; break; }
    if (!nonspace) return;
    a->sending = true;
    command(a,"send",draft(a)->text->str,0);
}

static void page_scroll(App *a, int delta) {
    if (!g_queue_is_empty(a->permissions)) a->permission_scroll = MAX(0,a->permission_scroll+delta);
    else if (a->dialog == OPEN || a->dialog == SWITCH || a->dialog == PALETTE)
        a->choice = CLAMP(a->choice+delta,0,MAX(0,options(a)-1));
    else if (a->dialog) a->detail_scroll = MAX(0,a->detail_scroll+delta);
    else a->chat_scroll = MAX(0,a->chat_scroll-delta);
}

static void mouse(App *a) {
    MEVENT m;
    if (getmouse(&m)!=OK) return;
    a->ctrl_t_chord = false;
    if (m.bstate & (BUTTON4_PRESSED | BUTTON5_PRESSED)) {
        page_scroll(a,(m.bstate & BUTTON4_PRESSED) ? -3 : 3);
        return;
    }
    Json *request = g_queue_peek_head(a->permissions);
    if (request) {
        for (int j=(int)a->hits->len-1; j>=0; --j) {
            Hit h = g_array_index(a->hits,Hit,j);
            if (m.x<h.x || m.x>=h.x+h.width || m.y<h.y || m.y>=h.y+h.height) continue;
            if (h.key == HIT_ALLOW) command(a,"permission","yes",num(request,"token"));
            else if (h.key == HIT_ALLOW_SESSION) command(a,"permission","always",num(request,"token"));
            else if (h.key == HIT_SUSPEND) command(a,"permission","suspend",num(request,"token"));
            else if (h.key == HIT_DECLINE) command(a,"permission","no",num(request,"token"));
            break;
        }
        return;
    }
    for (int j=(int)a->hits->len-1; j>=0; --j) {
        Hit h = g_array_index(a->hits,Hit,j);
        if (m.x<h.x || m.x>=h.x+h.width || m.y<h.y || m.y>=h.y+h.height) continue;
        int i = h.index;
        switch (h.key) {
        case HIT_GLOBAL_TODO: case HIT_GLOBAL_EDIT:
            a->project_row=i;
            if (h.key==HIT_GLOBAL_EDIT) show(a,EDIT_GLOBAL_TODO);
            else command(a,"global_todo.toggle",NULL,i);
            break;
        case HIT_ADD_GLOBAL_TODO: show(a,ADD_GLOBAL_TODO); break;
        case HIT_PROJECT_TODO: case HIT_PROJECT_TODO_EDIT:
            a->focus=PROJECT_TODOS;
            a->project_todo_row=i;
            if (h.key==HIT_PROJECT_TODO_EDIT) show(a,EDIT_PROJECT_TODO);
            else command(a,"todo.toggle",NULL,i);
            break;
        case HIT_ADD_PROJECT_TODO:
            a->show_project_todos = true;
            show(a,ADD_PROJECT_TODO);
            break;
        case HIT_TOGGLE_PROJECT_TODOS: toggle_project_todos(a); break;
        case HIT_QUEUE: show(a,QUEUE); break;
        case HIT_PROJECT: select_project(a,i); break;
        case HIT_JOB: inspect(a,focused_index(a),i); break;
        case HIT_FOLD: a->focus=SWARM; a->swarm_row=i+1; fold(a,i,0); break;
        case HIT_SLOT:
            a->focus=SWARM;
            a->swarm_row=1+a->branches->len+i;
            slot(a,i,m.x==h.x+h.width-1 ? 1 : m.x==h.x+h.width-5 ? -1 : 0);
            break;
        case HIT_CHAT: a->focus=CHAT; if (i) send_prompt(a); break;
        case HIT_TURN: inspect(a,i,-1); break;
        case HIT_ROW: a->choice=i; choose(a); break;
        default: input(a,h.key,h.key>=KEY_MIN);
        }
        break;
    }
}

static void picker_input(App *a, int k) {
    int n = options(a);
    if (k == KEY_UP || k == 16 || k == KEY_DOWN || k == 14) {
        if (n) a->choice = (a->choice + (k == KEY_UP || k == 16 ? n-1 : 1)) % n;
    } else if (k == KEY_HOME) a->choice = 0;
    else if (k == KEY_END) a->choice = MAX(0,n-1);
    else if (k == '\r') choose(a);
    else if (k == '\n') return;
    else if (k == '\t' && a->dialog == OPEN) {
        Json *item = at(a->matches,a->choice);
        if (!item) return;
        const char *path = str(item,"display");
        if (!*path) path = str(item,"path");
        field_set(&a->field,path);
        if (!g_str_has_suffix(path,"/")) g_string_append_c(a->field.text,'/');
        a->field.pos = a->field.text->len;
        search(a);
    } else {
        size_t length = a->field.text->len;
        edit(&a->field,k);
        if (length != a->field.text->len) {
            if (a->dialog == OPEN) search(a);
            else if (a->dialog == PALETTE) filter_commands(a);
            else filter_projects(a);
        }
    }
}

void input(App *a, wint_t key, bool special) {
    if (special && key == PASTE_END) {
        a->paste=false;
        if (a->dialog == OPEN) search(a);
        if (a->dialog == SWITCH) filter_projects(a);
        if (a->dialog == PALETTE) filter_commands(a);
        return;
    }
    if (special && key == PASTE_START) { a->paste=true; return; }
    if (!a->paste && !special && key == 17) { a->quit=true; return; }
    if (!a->state || COLS < 38 || LINES < 17 || (special && key == KEY_RESIZE)) return;
    if (a->paste || (!special && key >= 128)) {
        Editor *e = active_editor(a);
        if (e && !special && g_queue_is_empty(a->permissions)) {
            bool single = a->dialog == OPEN || a->dialog == SWITCH || a->dialog == PALETTE;
            wint_t ch = key == '\t' ? ' ' : (key == '\r' || key == '\n') ? (single ? ' ' : '\n') : key;
            insert(e,ch);
            if (!a->paste && a->dialog == OPEN) search(a);
            if (!a->paste && a->dialog == SWITCH) filter_projects(a);
            if (!a->paste && a->dialog == PALETTE) filter_commands(a);
        }
        return;
    }
    int k = key == KEY_ENTER ? '\r' : (int)key;
    if (k == KEY_MOUSE) { mouse(a); return; }
    if (k == KEY_PPAGE || k == KEY_NPAGE) {
        page_scroll(a,(k==KEY_PPAGE ? -1 : 1)*MAX(1,LINES/2)); return;
    }
    Json *request = g_queue_peek_head(a->permissions);
    if (request) {
        a->ctrl_t_chord = false;
        const char *kind = str(request,"kind");
        bool suspend_req = eq(kind,"suspend");
        bool tool = eq(kind,"tool");
        if (suspend_req) {
            if (matches_allow_key(str(a->state,"allow_key"), k) || k == 19)
                command(a,"permission","suspend",num(request,"token"));
            else if (k == 27)
                command(a,"permission","no",num(request,"token"));
        } else if (matches_allow_key(str(a->state,"allow_key"), k))
            command(a,"permission","yes",num(request,"token"));
        else if (tool && k == 1)
            command(a,"permission","always",num(request,"token"));
        else if (tool && num(request,"can_suspend") && k == 19)
            command(a,"permission","suspend",num(request,"token"));
        else if (k == 27)
            command(a,"permission","no",num(request,"token"));
        return;
    }
    if (k == 3 || k == 22) {
        Editor *e = active_editor(a);
        if (e) {
            if (k == 3) copy_editor(a, e);
            else paste_editor(a, e);
        }
        return;
    }
    if (a->ctrl_t_chord) {
        a->ctrl_t_chord = false;
        if (k == 27) return;
        if (k == 't' || k == 'T' || k == 20) toggle_project_todos(a);
        else if (k == 'a' || k == 'A') { a->show_project_todos = true; show(a,ADD_PROJECT_TODO); }
        else if (k == 'g' || k == 'G') show(a,ADD_GLOBAL_TODO);
        else if (k == 'h' || k == 'H') draft_today_helper(a,-1);
        else if (k == 'q' || k == 'Q') show(a,QUEUE);
        return;
    }
    if (k == 27) {
        if (a->dialog == CREATE_PROJECT) {
            a->dialog = OPEN;
            a->choice = CLAMP(a->choice, 0, MAX(0, count(a->matches)-1));
            return;
        }
        if (a->dialog == DETAILS) command(a,"cancel_ask",NULL,0);
        if (a->dialog) show(a,NONE);
        else a->focus=CHAT;
        return;
    }
    if (a->dialog == OPEN || a->dialog == SWITCH || a->dialog == PALETTE) {
        picker_input(a,k);
        return;
    }
    bool down = k==KEY_DOWN || k=='j', up = k==KEY_UP || k=='k';
    if (a->dialog) {
        int n = options(a);
        if (a->dialog == QUEUE && n && k == 'd') {
            command(a,"queue.delete",NULL,a->choice);
            if (a->choice >= n-1 && a->choice > 0) --a->choice;
        } else if (a->dialog == QUEUE && n && k == 'c') {
            command(a,"queue.clear",NULL,0);
            a->choice = 0;
        } else if (a->dialog == PANEL && k == KEY_HOME) a->detail_scroll = 0;
        else if (a->dialog == PANEL && k == KEY_END) a->detail_scroll = G_MAXINT/2;
        else if (n && k == KEY_HOME) a->choice = 0;
        else if (n && k == KEY_END) a->choice = n-1;
        else if (n && (down || up || k=='\t' || k==KEY_BTAB)) {
            a->choice=(a->choice+(up || k==KEY_BTAB ? n-1:1))%n;
        } else if (k == '\r') choose(a);
        else if (a->dialog == DETAILS && (k=='\t' || k==KEY_BTAB)) {
            int total;
            detail(a,-1,&total);
            a->node = (a->node+1+(k=='\t' ? 1:total))%(total+1)-1;
            a->detail_scroll = 0;
            field_set(&a->field,"");
        } else if (active_editor(a)) edit(active_editor(a),k);
        else if (up || down) page_scroll(a,up ? -1 : 1);
        return;
    }
    switch (k) {
    case '\t':
        if (a->focus == CHAT && !a->sending) {
            const char *d = draft(a)->text->str;
            if (d[0] == '/' && d[1] != '/' && !strchr(d, '\n')) {
                command(a, "complete", d, 0);
                return;
            }
        }
        cycle_focus(a, 1);
        return;
    case KEY_BTAB:
        cycle_focus(a, -1);
        return;
    case KEY_F(1): show(a,HELP); return;
    case KEY_F(2):
        a->hide_left=showing(a,PROJECTS);
        a->focus=a->hide_left ? CHAT : PROJECTS;
        a->project_row=initial_row(a);
        return;
    case KEY_F(3):
        a->hide_right=showing(a,SWARM);
        a->focus=a->hide_right ? CHAT : SWARM;
        return;
    case KEY_F(4): show(a,SETTINGS); return;
    case KEY_F(5): command(a,"refresh",NULL,0); notice(a,"Refreshing usage"); return;
    case KEY_F(6): toggle_project_todos(a); return;
    case KEY_F(7): command(a,"diff",NULL,0); return;
    case 2: a->hide_left=a->hide_right=!(a->hide_left || a->hide_right); a->focus=CHAT; return;
    case 7: inspect(a,focused_index(a),-1); return;
    case 11: show(a,PALETTE); return;
    case 14: show(a,OPEN); return;
    case 15: show(a,SWITCH); return;
    case 16: show(a,LEAD); return;
    case 18: a->focus=SWARM; a->swarm_row=MIN(nrows(a)-1,1+(int)a->branches->len); return;
    case 20: a->ctrl_t_chord = true; return;
    case 24: command(a,"cancel",NULL,0); return;
    }
    if (a->focus == CHAT) {
        if (k=='\r') send_prompt(a);
        else if (!a->sending && (k==KEY_UP || k==KEY_DOWN))
            move_vertical(draft(a), k==KEY_UP ? -1 : 1, a->composer_width);
        else if (!a->sending) edit(draft(a),k);
    } else if (a->focus == PROJECTS) {
        int n=left_rows(a), items=count(global_todos(a));
        if (up || down) a->project_row=(a->project_row+(up?n-1:1))%n;
        else if (k==KEY_HOME) a->project_row=0;
        else if (k==KEY_END) a->project_row=n-1;
        else if (k=='+') show(a,ADD_GLOBAL_TODO);
        else if (k=='a') draft_today_helper(a, a->project_row<items ? a->project_row : -1);
        else if (a->project_row<items) {
            if (k=='\r' || k==' ') command(a,"global_todo.toggle",NULL,a->project_row);
            if (k=='e') show(a,EDIT_GLOBAL_TODO);
            if (k=='d') show(a,DELETE_GLOBAL_TODO);
        } else if (k=='d') show(a,REMOVE_PROJECT);
        else if (k=='\r') select_project(a,a->project_row-items);
    } else if (a->focus == PROJECT_TODOS) {
        int n=count(todos(a));
        if (n && (up || down)) a->project_todo_row=(a->project_todo_row+(up?n-1:1))%n;
        else if (n && k==KEY_HOME) a->project_todo_row=0;
        else if (n && k==KEY_END) a->project_todo_row=n-1;
        else if (k=='a' || k=='+') show(a,ADD_PROJECT_TODO);
        else if (n && (k=='\r' || k==' ')) command(a,"todo.toggle",NULL,a->project_todo_row);
        else if (n && k=='e') show(a,EDIT_PROJECT_TODO);
        else if (n && k=='d') show(a,DELETE_PROJECT_TODO);
    } else {
        int n = nrows(a), row = a->swarm_row, jobs = a->branches->len;
        if (up || down) a->swarm_row=(row+(up?n-1:1))%n;
        else if (row > jobs) {
            if (k=='+' || k=='=' || k=='-' || k==' ' || k=='\r')
                slot(a,row-jobs-1,k=='-' ? -1 : k=='+' || k=='=' ? 1 : 0);
        } else if (k=='\r') inspect(a,focused_index(a),row ? branch(a,row-1).index : -1);
        else if (row && k==' ') fold(a,row-1,0);
        else if (row && (k=='h' || k==KEY_LEFT)) fold(a,row-1,-1);
        else if (row && (k=='l' || k==KEY_RIGHT)) fold(a,row-1,1);
    }
}
