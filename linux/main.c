#include "ui.h"
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <locale.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

static volatile sig_atomic_t interrupted;
static void handle_stop(int sig) { interrupted = sig; }

static void start_engine(char **argv) {
    char executable[PATH_MAX];
    ssize_t n = readlink("/proc/self/exe", executable, sizeof executable - 1);
    if (n <= 0 || n >= (ssize_t)sizeof executable - 1) { perror("wranglr"); exit(1); }
    executable[n] = 0;
    GPtrArray *args = g_ptr_array_new();
    const char *base[] = {"python3", "-I", "-B", "-u", executable, NULL};
    for (int i=0; base[i]; ++i) g_ptr_array_add(args, (void *)base[i]);
    for (int i=1; argv[i]; ++i) g_ptr_array_add(args, argv[i]);
    g_ptr_array_add(args, NULL);
    execvp("python3", (char **)args->pdata);
    perror("Wranglr requires Python 3.11+");
    _exit(127);
}

void command(App *a, const char *op, const char *arg, int id) {
    Json *obj = json_object_new_object();
    json_object_object_add(obj, "op", json_object_new_string(op));
    json_object_object_add(obj, "arg", json_object_new_string(arg ? arg : ""));
    json_object_object_add(obj, "id", json_object_new_int(id));
    Json *turn = a->dialog == DETAILS ? at(turns(a), a->turn) : focused_turn(a);
    json_object_object_add(obj, "turn", json_object_new_int(num(turn, "id")));
    json_object_object_add(obj, "selected", json_object_new_int(a->selected));
    g_string_append(a->outbox, json_object_to_json_string_ext(obj, JSON_C_TO_STRING_PLAIN));
    g_string_append_c(a->outbox, '\n');
    json_object_put(obj);
}

/* Both pipes can fill at once during a large paste or history refresh. */
static void flush_commands(App *a) {
    while (a->outbox->len) {
        ssize_t sent = write(a->fd, a->outbox->str, a->outbox->len);
        if (sent < 0 && errno == EINTR) continue;
        if (sent < 0 && errno == EAGAIN) return;
        if (sent <= 0) { a->quit = true; break; }
        g_string_erase(a->outbox, 0, sent);
    }
}

void notice(App *a, const char *message) {
    g_free(a->notice);
    a->notice = g_strdup(message);
    a->until = g_get_monotonic_time() + 3500000;
}

static void editor_free(gpointer pointer) {
    Editor *editor = pointer;
    g_string_free(editor->text, TRUE);
    g_free(editor);
}

static bool workers_running(Json *jobs, const char *key) {
    for (int i=0; i<count(jobs); ++i) {
        Json *job = at(jobs,i);
        if (eq(key, str(job,"provider")) && !num(job,"ended") && num(job,"started")
            && !eq(str(job,"status"),"working")) return true;
        if (workers_running(get(job,"children"),key)) return true;
    }
    return false;
}

static bool running(App *a, const char *key) {
    if (!num(current(a), "active")) return false;
    Json *items=turns(a);
    for (int i=count(items)-1; i>=0; --i) {
        Json *turn=at(items,i);
        if (num(turn,"ended")) continue;
        const char *status=str(turn,"status");
        if ((eq(status,"planning") || eq(status,"synthesizing") || eq(status,"reviewing")) && eq(key,str(turn,"lead"))) return true;
        if (workers_running(get(turn,"jobs"),key)) return true;
    }
    return false;
}

static void add_job(App *a, Json *job, int depth, bool visible) {
    int index = a->jobs->len;
    g_ptr_array_add(a->jobs, job);
    bool expanded = eq(str(job, "role"), "lead") !=
                    g_hash_table_contains(a->folds, GINT_TO_POINTER(index+1));
    if (visible) {
        Branch b = { job, depth, index, expanded };
        g_array_append_val(a->branches, b);
    }
    Json *children = get(job, "children");
    for (int j=0; j<count(children); ++j) add_job(a, at(children,j), depth+1, visible && expanded);
}

void rebuild(App *a) {
    g_ptr_array_set_size(a->jobs, 0);
    g_ptr_array_set_size(a->providers, 0);
    g_array_set_size(a->branches, 0);
    Json *jobs = get(focused_turn(a), "jobs");
    for (int i=0; i<count(jobs); ++i) add_job(a, at(jobs,i), 0, true);
    Json *providers = get(a->state, "providers");
    for (int group=0; group<5; ++group) {
        for (int i=0; i<count(providers); ++i) {
            Json *p = at(providers,i);
            const char *key = str(p,"key");
            if (!group) json_object_object_add(p, "busy", json_object_new_boolean(running(a,key)));
            bool busy = num(p,"busy");
            int rank = busy ? 0 : eq(key, str(a->state,"lead")) ? 1 :
                       num(p,"slots") ? 2 : num(p,"installed") ? 3 : 4;
            if (rank == group) g_ptr_array_add(a->providers, p);
        }
    }
    a->swarm_row = CLAMP(a->swarm_row, 0, nrows(a)-1);
}

static void sync_drafts(App *a, Json *projects) {
    Json *previous = get(a->state, "projects");
    // The bridge appends new projects and preserves the order of survivors.
    int next = 0;
    for (int i=0; i<count(previous); ++i) {
        if (eq(str(at(previous,i),"path"), str(at(projects,next),"path"))) ++next;
        else if (next < (int)a->drafts->len) g_ptr_array_remove_index(a->drafts, next);
    }
    if ((int)a->drafts->len > count(projects)) g_ptr_array_set_size(a->drafts, count(projects));
    while ((int)a->drafts->len < count(projects)) {
        Editor *e = g_new0(Editor, 1);
        e->text = g_string_new(NULL);
        g_ptr_array_add(a->drafts, e);
    }
}

static void restore_terminal(App *a) {
    if (a->diff_file) {
        unlink(a->diff_file);
        g_clear_pointer(&a->diff_file,g_free);
    }
    signal(SIGINT,handle_stop);
    reset_prog_mode();
    fputs("\033[?2004h",stdout);
    fflush(stdout);
    clearok(stdscr,TRUE);
}

/* The editor owns the tty while the main loop keeps draining bridge events. */
static bool open_diff(App *a, const char *text) {
    g_autofree char *nvim = g_find_program_in_path("nvim");
    if (!nvim || a->viewer || !g_queue_is_empty(a->permissions)) return false;
    int fd = g_file_open_tmp("wranglr-diff-XXXXXX", &a->diff_file, NULL);
    if (fd < 0) return false;
    size_t left = strlen(text);
    while (left) {
        ssize_t n=write(fd,text,left);
        if (n<0 && errno==EINTR) continue;
        if (n<=0) break;
        left-=n;
        text+=n;
    }
    if (close(fd) || left) {
        unlink(a->diff_file);
        g_clear_pointer(&a->diff_file,g_free);
        return false;
    }
    char *args[]={nvim,"-u","NONE","-i","NONE","--noplugin","-n","-R","-M",
                  "--cmd","set nomodeline","-c","setlocal filetype=diff","--",a->diff_file,NULL};
    def_prog_mode();
    fputs("\033[?2004l",stdout);
    endwin();
    if (!g_spawn_async(NULL,args,NULL,G_SPAWN_DO_NOT_REAP_CHILD | G_SPAWN_CHILD_INHERITS_STDIN,
                       NULL,NULL,&a->viewer,NULL)) {
        restore_terminal(a);
        return false;
    }
    signal(SIGINT,SIG_IGN);
    return true;
}

static void start_suspend(App *a, Json *obj) {
    int token = num(obj, "token");
    if (token <= 0) return;
    if (a->viewer) {
        command(a, "suspend_done", "busy", token);
        return;
    }
    Json *argv_json = get(obj, "argv");
    int argc = json_object_is_type(argv_json, json_type_array) ? count(argv_json) : 0;
    if (argc <= 0) {
        command(a, "suspend_done", "error", token);
        return;
    }
    g_autoptr(GPtrArray) args = g_ptr_array_new();
    for (int i = 0; i < argc; ++i) {
        const char *s = json_object_get_string(at(argv_json, i));
        if (!s) {
            command(a, "suspend_done", "error", token);
            return;
        }
        g_ptr_array_add(args, (gpointer)s);
    }
    if (!*(const char *)g_ptr_array_index(args, 0)) {
        command(a, "suspend_done", "error", token);
        return;
    }
    g_ptr_array_add(args, NULL);
    const char *cwd = str(obj, "cwd");
    const char *banner = str(obj, "banner");
    def_prog_mode();
    fputs("\033[?2004l", stdout);
    endwin();
    if (*banner) {
        fputs(banner, stdout);
        fputc('\n', stdout);
    }
    fflush(stdout);
    if (!g_spawn_async(*cwd ? cwd : NULL, (char **)args->pdata, NULL,
                       G_SPAWN_DO_NOT_REAP_CHILD | G_SPAWN_CHILD_INHERITS_STDIN | G_SPAWN_SEARCH_PATH,
                       NULL, NULL, &a->viewer, NULL)) {
        restore_terminal(a);
        command(a, "suspend_done", "error", token);
        return;
    }
    a->suspend_token = token;
    signal(SIGINT, SIG_IGN);
}

static bool viewer_active(App *a, bool closing) {
    if (!a->viewer) return false;
    if (closing) kill(a->viewer,SIGKILL);
    int status=0;
    pid_t pid;
    do { pid=waitpid(a->viewer,&status,closing ? 0 : WNOHANG); } while (pid<0 && errno==EINTR);
    if (!pid) return true;
    int tok = a->suspend_token;
    a->suspend_token = 0;
    g_spawn_close_pid(a->viewer);
    a->viewer=0;
    restore_terminal(a);
    if (tok > 0) {
        if (!closing) {
            char code_str[16];
            int code = (pid > 0 && WIFEXITED(status)) ? WEXITSTATUS(status) : -1;
            snprintf(code_str, sizeof code_str, "%d", code);
            command(a, "suspend_done", code_str, tok);
        }
    } else if (pid<0 || !WIFEXITED(status) || WEXITSTATUS(status)) {
        notice(a,"Neovim failed · try /diff");
    }
    return false;
}

static void receive(App *a, Json *obj) {
    const char *event = str(obj, "event");
    if (eq(event, "state")) {
        Json *projects = get(obj, "projects");
        int selected = CLAMP(num(obj, "selected"), 0, MAX(0, count(projects)-1));
        sync_drafts(a, projects);
        Json *old = provider(a, a->swarm_row-1-(int)a->branches->len);
        bool switched = !eq(str(current(a),"path"), str(at(projects,selected),"path"));
        bool changed = switched || count(turns(a)) != count(get(obj,"turns")) ||
                       num(obj,"focus") != num(a->state,"focus");
        a->selected = selected;
        if (changed) {
            a->chat_scroll = a->tree_scroll = a->swarm_row = 0;
            g_hash_table_remove_all(a->folds);
        }
        Json *prev = a->state;
        a->state = json_object_get(obj);
        if (switched) {
            g_clear_pointer(&a->panel,json_object_put);
            a->project_row = initial_row(a);
            a->project_todo_row = 0;
            a->ctrl_t_chord = false;
            if (a->dialog != OPEN && a->dialog != CREATE_PROJECT) a->dialog = NONE;
        }
        if (a->dialog == SWITCH && count(projects) != count(get(prev,"projects"))) filter_projects(a);
        a->project_row = CLAMP(a->project_row, 0, left_rows(a)-1);
        a->project_todo_row = CLAMP(a->project_todo_row, 0, MAX(0, count(todos(a))-1));
        if (a->dialog == QUEUE)
            a->choice = CLAMP(a->choice, 0, MAX(0, count(queue_items(a))-1));
        rebuild(a);
        if (old && !changed)
            for (guint i=0; i<a->providers->len; ++i)
                if (eq(str(old,"key"), str(provider(a,i),"key"))) a->swarm_row = 1+a->branches->len+i;
        json_object_put(prev);
    } else if (eq(event, "matches")) {
        if (a->dialog != OPEN || num(obj,"id") < a->search_seq) return;
        json_object_put(a->matches);
        a->matches = json_object_get(get(obj,"items"));
        a->choice = CLAMP(a->choice, 0, MAX(0,count(a->matches)-1));
        if (a->pending_open) open_project(a);
    } else if (eq(event, "picker_error") || eq(event, "opened")) {
        if ((a->dialog != OPEN && a->dialog != CREATE_PROJECT) || num(obj,"id") < a->search_seq) return;
        g_clear_pointer(&a->picker_error, g_free);
        if (eq(event, "picker_error")) {
            a->dialog = OPEN;
            a->picker_error = g_strdup(str(obj,"text"));
        } else {
            a->dialog = NONE;
            a->focus = CHAT;
            a->pending_open = false;
            g_clear_pointer(&a->matches, json_object_put);
            g_clear_pointer(&a->create_path, g_free);
            g_clear_pointer(&a->create_display, g_free);
        }
    } else if (eq(event, "sent")) {
        a->sending = false;
        int idx = num(obj, "selected");
        if (idx >= 0 && idx < (int)a->drafts->len)
            field_set(g_ptr_array_index(a->drafts, idx), "");
    } else if (eq(event,"panel") || eq(event,"nvim")) {
        if (eq(event,"nvim")) {
            if (open_diff(a,str(obj,"text"))) return;
            notice(a,"Neovim unavailable · showing diff here");
        }
        json_object_put(a->panel);
        a->panel=json_object_get(obj);
        a->dialog=PANEL;
        a->detail_scroll=0;
        a->ctrl_t_chord=false;
    } else if (eq(event, "completed")) {
        int idx = num(obj, "selected");
        if (idx >= 0 && idx < (int)a->drafts->len)
            field_set(g_ptr_array_index(a->drafts, idx), str(obj, "text"));
    } else if (eq(event, "skill")) {
        g_free(a->skill);
        a->skill = g_strdup(str(obj, "text"));
        json_object_put(a->commands);
        a->commands = json_object_get(get(obj, "commands"));
    } else if (eq(event, "notice")) {
        a->sending = false;
        notice(a, str(obj, "text"));
    } else if (eq(event,"suspend")) {
        start_suspend(a, obj);
    } else if (eq(event,"permission")) {
        g_queue_push_tail(a->permissions, json_object_get(obj));
    } else if (eq(event,"resolved")) {
        for (GList *it=a->permissions->head; it; it=it->next) {
            if (num(it->data,"token") == num(obj,"token")) {
                json_object_put(it->data);
                g_queue_delete_link(a->permissions,it);
                a->permission_scroll=0;
                break;
            }
        }
    }
}

static void drop_json(gpointer p) { json_object_put(p); }

static bool pump(App *a, int fd, GString *buf) {
    char block[16384];
    bool dirty = false;
    for (;;) {
        ssize_t n = read(fd, block, sizeof block);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 && errno == EAGAIN) return dirty;
        if (n <= 0) { a->quit = true; return dirty; }
        g_string_append_len(buf, block, n);
        char *end;
        while ((end = memchr(buf->str, '\n', buf->len))) {
            *end = 0;
            Json *obj = json_tokener_parse(buf->str);
            if (obj) {
                if (json_object_is_type(obj, json_type_object)) {
                    receive(a, obj);
                    dirty = true;
                }
                json_object_put(obj);
            }
            g_string_erase(buf, 0, end - buf->str + 1);
        }
    }
}

int main(int argc, char **argv) {
    setlocale(LC_ALL, "");
    for (int i=1; i<argc; ++i) {
        if (eq(argv[i], "--")) break;
        if (eq(argv[i],"--doctor") || eq(argv[i],"--tailnet") || eq(argv[i],"--claude-status") || eq(argv[i],"--herdr") ||
            eq(argv[i],"--help") || eq(argv[i],"-h") || eq(argv[i],"--list") || eq(argv[i],"-l"))
            start_engine(argv);
        if (argv[i][0] == '-' && argv[i][1] && !eq(argv[i], "-n") && !eq(argv[i], "--new") && !eq(argv[i], "--no-git"))
            start_engine(argv);
    }
    if (!isatty(0) || !isatty(1)) {
        fputs("Wranglr needs an interactive terminal. Use ssh -t for remote commands.\n", stderr);
        return 2;
    }
    int to[2], from[2];
    if (pipe2(to,O_CLOEXEC) || pipe2(from,O_CLOEXEC)) { perror("pipe"); return 1; }
    pid_t pid = fork();
    if (pid < 0) { perror("fork"); return 1; }
    if (!pid) {
        if (dup2(to[0],0) < 0 || dup2(from[1],1) < 0) _exit(1);
        start_engine(argv);
    }
    close(to[0]); close(from[1]);
    fcntl(from[0], F_SETFL, O_NONBLOCK);
    fcntl(to[1], F_SETFL, O_NONBLOCK);
    App a = {.fd=to[1], .outbox=g_string_new(NULL), .focus=CHAT, .selected=-1, .field={g_string_new(NULL),0},
             .drafts=g_ptr_array_new_with_free_func(editor_free), .permissions=g_queue_new(),
             .providers=g_ptr_array_new(), .jobs=g_ptr_array_new(),
             .hits=g_array_new(FALSE,FALSE,sizeof(Hit)), .branches=g_array_new(FALSE,FALSE,sizeof(Branch)),
             .switch_rows=g_array_new(FALSE,FALSE,sizeof(int)),
             .palette_rows=g_array_new(FALSE,FALSE,sizeof(int)),
             .folds=g_hash_table_new(g_direct_hash,g_direct_equal)};
    GString *buf = g_string_new(NULL);
    initscr(); raw(); nonl(); noecho(); keypad(stdscr,TRUE); set_escdelay(40);
    signal(SIGPIPE,SIG_IGN);
    signal(SIGTERM,handle_stop); signal(SIGHUP,handle_stop); signal(SIGINT,handle_stop);
    palette();
    mousemask(BUTTON1_PRESSED | BUTTON4_PRESSED | BUTTON5_PRESSED,NULL);
    define_key("\033[200~",PASTE_START);
    define_key("\033[201~",PASTE_END);
    fputs("\033[?2004h",stdout); fflush(stdout);
    bool dirty=true, failed=false;
    time_t tick=0;
    while (!a.quit && !interrupted) {
        flush_commands(&a);
        dirty |= pump(&a,from[0],buf);
        if (a.quit) { failed=true; break; }
        if (a.viewer) {
            if (viewer_active(&a,false)) { g_usleep(50000); continue; }
            flush_commands(&a);
            if (a.quit) { failed=true; break; }
            dirty=true;
        }
        if (dirty || tick != time(NULL)) { draw(&a); tick=time(NULL); dirty=false; }
        timeout(50);
        wint_t key;
        int code;
        while (!a.quit && (code=get_wch(&key)) != ERR) {
            dirty |= pump(&a,from[0],buf);
            if (a.quit) { failed=true; break; }
            if (a.viewer) break;
            input(&a,key,code==KEY_CODE_YES);
            dirty=true;
            timeout(0);
        }
    }
    // Keep an edit followed immediately by Ctrl+Q in the same input burst.
    viewer_active(&a,true);
    if (!failed && !interrupted) flush_commands(&a);
    close(to[1]);
    fputs("\033[?2004l",stdout); endwin();
    // EOF cancels active calls. Drain final events so the engine can shut down cleanly.
    fcntl(from[0], F_SETFL, 0);
    char rest[8192];
    for (;;) {
        ssize_t n=read(from[0],rest,sizeof rest);
        if (n==0 || (n<0 && errno!=EINTR)) break;
    }
    close(from[0]);
    int status=0;
    while (waitpid(pid,&status,0)<0 && errno==EINTR) {}
    if (failed) fputs("Wranglr engine exited. Check Python 3.11+ and your project path.\n",stderr);
    json_object_put(a.state);
    json_object_put(a.matches);
    json_object_put(a.panel);
    json_object_put(a.commands);
    g_queue_free_full(a.permissions,drop_json);
    g_ptr_array_unref(a.drafts); g_ptr_array_unref(a.providers); g_ptr_array_unref(a.jobs);
    g_array_free(a.branches, TRUE); g_array_free(a.hits, TRUE); g_hash_table_unref(a.folds);
    g_array_free(a.switch_rows, TRUE);
    g_array_free(a.palette_rows, TRUE);
    g_string_free(a.outbox,TRUE);
    g_string_free(a.field.text,TRUE); g_string_free(buf,TRUE);
    g_free(a.skill); g_free(a.notice); g_free(a.picker_error); g_free(a.create_path); g_free(a.create_display);
    return failed || !WIFEXITED(status) || WEXITSTATUS(status);
}
