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

typedef enum { PROJECTS, CHAT, SWARM } Column;
typedef enum { NONE, OPEN, SWITCH, LEAD, SETTINGS, POLICY, DETAILS, HELP, SKILL,
               ADD_TODO, EDIT_TODO, DELETE_TODO } Dialog;
enum { TEXT=1, DIM, GOLD, GREEN, BLUE, RED, LILAC, COAL, BAR, SEND };
enum { PASTE_START=KEY_MAX+5, PASTE_END, HIT_PROJECT, HIT_JOB, HIT_FOLD, HIT_SLOT, HIT_ROW, HIT_CHAT, HIT_TURN,
       HIT_TODO, HIT_EDIT };
typedef struct { GString *text; size_t pos; } Editor;
typedef struct { Json *job; int depth, index; bool expanded; } Branch;
typedef struct { int y, x, height, width, key, index; } Hit;
typedef struct {
    Json *state;
    GQueue *permissions;
    GString *outbox;
    GPtrArray *drafts, *providers, *jobs;
    GArray *branches, *hits;
    GHashTable *folds;
    Editor field;
    char *skill, *notice;
    gint64 until;
    int fd, selected, project_row, swarm_row, chat_scroll, tree_scroll;
    int choice, turn, node, detail_scroll, permission_scroll;
    Column focus;
    Dialog dialog;
    bool hide_left, hide_right, paste, sending, quit;
} App;

static inline Json *current(App *a) { return at(get(a->state, "projects"), a->selected); }
static inline Json *todos(App *a) { return get(a->state, "todos"); }
static inline int left_rows(App *a) { return count(todos(a)) + count(get(a->state,"projects")); }
static inline int initial_row(App *a) {
    int n = count(todos(a));
    if (n && 2*n+3+a->selected >= LINES-10) return 0;
    return n+a->selected;
}
static inline Json *turns(App *a) { return get(a->state, "turns"); }
static inline Json *latest(App *a) { return at(turns(a), count(turns(a))-1); }
static inline Json *provider(App *a, int i) {
    return i < 0 || i >= (int)a->providers->len ? NULL : g_ptr_array_index(a->providers, i);
}
static inline int nrows(App *a) { return 1 + a->branches->len + a->providers->len; }
static inline Branch branch(App *a, int idx) { return g_array_index(a->branches, Branch, idx); }
static inline Editor *draft(App *a) { return g_ptr_array_index(a->drafts, a->selected); }
static inline const char *lead(App *a) {
    return num(current(a), "active") ? str(latest(a), "lead") : str(a->state, "lead");
}

static inline bool showing(App *a, Column panel) {
    if (a->focus == panel) return true;
    if (panel == SWARM) return !a->hide_right && COLS >= 108;
    return !a->hide_left && COLS >= 81 && (COLS >= 108 || a->focus != SWARM);
}

void command(App *, const char *op, const char *arg, int id);
void notice(App *, const char *message);
void rebuild(App *);
void input(App *, wint_t key, bool special);
void field_set(Editor *, const char *);
void palette(void);
void draw(App *);
int options(App *);
Json *detail_job(App *);

extern const char *policies[];
