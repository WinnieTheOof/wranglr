#pragma once
#include <glib.h>
#include <json-c/json.h>
#include <curses.h>
#include <stdbool.h>
#include <stdint.h>
#include <time.h>
#include <wchar.h>

typedef struct json_object Json;
static inline Json *get(Json *o, const char *k) { return o ? json_object_object_get(o, k) : NULL; }
static inline const char *str(Json *o, const char *k) {
    Json *v = get(o, k);
    return v ? json_object_get_string(v) : "";
}
static inline int num(Json *o, const char *k) { return json_object_get_int(get(o, k)); }
static inline int count(Json *a) { return a ? (int)json_object_array_length(a) : 0; }
static inline Json *at(Json *a, int i) { return i < 0 || i >= count(a) ? NULL : json_object_array_get_idx(a, i); }
static inline bool eq(const char *a, const char *b) { return !g_strcmp0(a, b); }

typedef enum { PROJECTS, CHAT, PROJECT_TODOS, SWARM } Column;
typedef enum { NONE, OPEN, SWITCH, LEAD, SETTINGS, POLICY, DETAILS, HELP, SKILL,
               ADD_GLOBAL_TODO, EDIT_GLOBAL_TODO, DELETE_GLOBAL_TODO,
               ADD_PROJECT_TODO, EDIT_PROJECT_TODO, DELETE_PROJECT_TODO,
               REMOVE_PROJECT, QUEUE, PANEL, PALETTE, ALLOW_KEY, CREATE_PROJECT } Dialog;
enum { TEXT=1, DIM, GOLD, GREEN, BLUE, RED, LILAC, COAL, BAR, SEND };
enum { PASTE_START=KEY_MAX+5, PASTE_END, HIT_PROJECT, HIT_JOB, HIT_FOLD, HIT_SLOT, HIT_ROW, HIT_CHAT, HIT_TURN,
       HIT_GLOBAL_TODO, HIT_GLOBAL_EDIT, HIT_ADD_GLOBAL_TODO,
       HIT_PROJECT_TODO, HIT_PROJECT_TODO_EDIT, HIT_ADD_PROJECT_TODO, HIT_TOGGLE_PROJECT_TODOS, HIT_QUEUE,
       HIT_ALLOW, HIT_ALLOW_SESSION, HIT_SUSPEND, HIT_DECLINE };
typedef struct { GString *text; size_t pos; } Editor;
typedef struct { Json *job; int depth, index; bool expanded; } Branch;
typedef struct { int y, x, height, width, key, index; } Hit;
typedef struct {
    Json *state, *matches, *panel, *commands;
    GQueue *permissions;
    GString *outbox;
    GPtrArray *drafts, *providers, *jobs;
    GArray *branches, *hits, *switch_rows, *palette_rows;
    GHashTable *folds;
    Editor field;
    char *skill, *notice, *picker_error, *diff_file, *create_path, *create_display;
    GPid viewer;
    gint64 until;
    int fd, selected, project_row, project_todo_row, swarm_row, chat_scroll, tree_scroll;
    int choice, turn, node, detail_scroll, permission_scroll, search_seq, composer_width, suspend_token;
    Column focus;
    Dialog dialog;
    bool hide_left, hide_right, show_project_todos, ctrl_t_chord, paste, sending, quit, pending_open;
} App;

static inline Json *current(App *a) { return at(get(a->state, "projects"), a->selected); }
static inline int switch_index(App *a, int row) { return g_array_index(a->switch_rows, int, row); }
static inline int palette_index(App *a, int row) { return g_array_index(a->palette_rows, int, row); }
static inline Json *todos(App *a) { return get(a->state, "todos"); }
static inline Json *global_todos(App *a) { return get(a->state, "global_todos"); }
static inline Json *queue_items(App *a) { return get(a->state, "queue"); }
static inline int left_rows(App *a) { return count(global_todos(a)) + count(get(a->state,"projects")); }
static inline int initial_row(App *a) {
    int n = count(global_todos(a));
    if (n && 2*n+3+a->selected >= LINES-10) return 0;
    return n+a->selected;
}
static inline Json *turns(App *a) { return get(a->state, "turns"); }
static inline int focused_index(App *a) {
    Json *items=turns(a);
    int id=num(a->state, "focus");
    if (id) for (int i=count(items)-1; i>=0; --i)
        if (num(at(items,i),"id")==id) return i;
    return count(items)-1;
}
static inline Json *focused_turn(App *a) { return at(turns(a), focused_index(a)); }
static inline Json *provider(App *a, int i) {
    return i < 0 || i >= (int)a->providers->len ? NULL : g_ptr_array_index(a->providers, i);
}
static inline int nrows(App *a) { return 1 + a->branches->len + a->providers->len; }
static inline Branch branch(App *a, int idx) { return g_array_index(a->branches, Branch, idx); }
static inline Editor *draft(App *a) { return g_ptr_array_index(a->drafts, a->selected); }
static inline const char *lead(App *a) {
    Json *turn=focused_turn(a);
    return turn && !num(turn,"ended") ? str(turn,"lead") : str(a->state, "lead");
}

static inline bool showing(App *a, Column panel) {
    if (panel == PROJECT_TODOS) return a->show_project_todos;
    if (a->focus == panel) return true;
    if (panel == SWARM) return !a->hide_right && COLS >= 108;
    return !a->hide_left && COLS >= 81 && (COLS >= 108 || a->focus != SWARM);
}

void command(App *, const char *op, const char *arg, int id);
void notice(App *, const char *message);
void rebuild(App *);
void input(App *, wint_t key, bool special);
void field_set(Editor *, const char *);
void filter_projects(App *);
void filter_commands(App *);
void open_project(App *);
void palette(void);
void draw(App *);
int options(App *);
Json *detail_job(App *);
int allow_key_index(const char *key);

#define ALLOW_KEY_COUNT 5
extern const char *policies[];
extern const char *allow_keys[];
extern const char *allow_key_labels[];
extern const char *allow_key_hints[];
extern const char *allow_key_notes[];
