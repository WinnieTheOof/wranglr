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
    g_autofree char *dir = g_path_get_dirname(executable);
    g_autofree char *bridge = g_build_filename(dir, "..", "linux", "bridge.py", NULL);
    GPtrArray *args = g_ptr_array_new();
    const char *base[] = {"python3", "-I", "-B", "-u", bridge, NULL};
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
    json_object_object_add(obj, "turn", json_object_new_int(num(at(turns(a), a->turn), "id")));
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

static bool running(App *a, const char *key) {
    if (!num(current(a), "active")) return false;
    Json *turn = latest(a);
    if (!eq(str(turn, "status"), "working") && eq(key, str(turn, "lead"))) return true;
    for (guint i=0; i<a->jobs->len; ++i) {
        Json *job = g_ptr_array_index(a->jobs, i);
        if (eq(key, str(job,"provider")) && !num(job,"ended") && num(job,"started")
            && !eq(str(job,"status"),"working")) return true;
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
    Json *jobs = get(latest(a), "jobs");
    for (int i=0; i<count(jobs); ++i) add_job(a, at(jobs,i), 0, true);
    Json *providers = get(a->state, "providers");
    for (int group=0; group<5; ++group) {
        for (int i=0; i<count(providers); ++i) {
            Json *p = at(providers,i);
            const char *key = str(p,"key");
            bool busy = running(a, key);
            int rank = busy ? 0 : eq(key, str(a->state,"lead")) ? 1 :
                       num(p,"slots") ? 2 : num(p,"installed") ? 3 : 4;
            if (rank == group) {
                json_object_object_add(p, "busy", json_object_new_boolean(busy));
                g_ptr_array_add(a->providers, p);
            }
        }
    }
    a->swarm_row = CLAMP(a->swarm_row, 0, nrows(a)-1);
}

static void receive(App *a, Json *obj) {
    const char *event = str(obj, "event");
    if (eq(event, "state")) {
        int selected = num(obj, "selected");
        while ((int)a->drafts->len < count(get(obj, "projects"))) {
            Editor *e = g_new0(Editor, 1);
            e->text = g_string_new(NULL);
            g_ptr_array_add(a->drafts, e);
        }
        Json *old = provider(a, a->swarm_row-1-(int)a->branches->len);
        bool switched = selected != a->selected;
        bool changed = switched || count(turns(a)) != count(get(obj,"turns"));
        if (changed) {
            a->chat_scroll = a->tree_scroll = a->swarm_row = 0;
            a->selected = selected;
            g_hash_table_remove_all(a->folds);
        }
        Json *prev = a->state;
        a->state = json_object_get(obj);
        if (switched) {
            a->project_row = initial_row(a);
            a->dialog = NONE;
        }
        a->project_row = CLAMP(a->project_row, 0, left_rows(a)-1);
        rebuild(a);
        if (old && !changed)
            for (guint i=0; i<a->providers->len; ++i)
                if (eq(str(old,"key"), str(provider(a,i),"key"))) a->swarm_row = 1+a->branches->len+i;
        json_object_put(prev);
    } else if (eq(event, "sent")) {
        a->sending = false;
        field_set(g_ptr_array_index(a->drafts, num(obj, "selected")), "");
    } else if (eq(event, "skill")) {
        g_free(a->skill);
        a->skill = g_strdup(str(obj, "text"));
    } else if (eq(event, "notice")) {
        a->sending = false;
        notice(a, str(obj, "text"));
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
            if (obj) { receive(a, obj); json_object_put(obj); dirty = true; }
            g_string_erase(buf, 0, end - buf->str + 1);
        }
    }
}

int main(int argc, char **argv) {
    setlocale(LC_ALL, "");
    for (int i=1; i<argc; ++i)
        if (eq(argv[i],"--doctor") || eq(argv[i],"--claude-status") || eq(argv[i],"--herdr") ||
            eq(argv[i],"--help") || eq(argv[i],"-h")) start_engine(argv);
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
        if (dirty || tick != time(NULL)) { draw(&a); tick=time(NULL); dirty=false; }
        timeout(50);
        wint_t key;
        int code;
        while (!a.quit && (code=get_wch(&key)) != ERR) {
            input(&a,key,code==KEY_CODE_YES);
            dirty=true;
            timeout(0);
        }
    }
    // Keep an edit followed immediately by Ctrl+Q in the same input burst.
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
    g_queue_free_full(a.permissions,drop_json);
    g_ptr_array_unref(a.drafts); g_ptr_array_unref(a.providers); g_ptr_array_unref(a.jobs);
    g_array_free(a.branches, TRUE); g_array_free(a.hits, TRUE); g_hash_table_unref(a.folds);
    g_string_free(a.outbox,TRUE);
    g_string_free(a.field.text,TRUE); g_string_free(buf,TRUE);
    g_free(a.skill); g_free(a.notice);
    return failed || !WIFEXITED(status) || WEXITSTATUS(status);
}
