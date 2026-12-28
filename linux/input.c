#include "ui.h"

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
    if (a->dialog == ADD_TODO || a->dialog == EDIT_TODO) return &a->field;
    if (a->dialog == OPEN || (a->dialog == DETAILS && eq(str(detail_job(a),"role"),"lead")
        && !num(a->state,"asking"))) return &a->field;
    if (a->focus == CHAT && !a->dialog && !a->sending) return draft(a);
    return NULL;
}

static void show(App *a, Dialog dialog) {
    a->dialog = dialog;
    a->choice = a->detail_scroll = 0;
    field_set(&a->field,"");
    if (dialog == EDIT_TODO) field_set(&a->field,str(at(todos(a),a->project_row),"text"));
    if (dialog == SWITCH) a->choice = a->selected;
    if (dialog == LEAD)
        for (guint i=0; i<a->providers->len; ++i)
            if (eq(str(provider(a,i),"key"),str(a->state,"lead"))) a->choice = i;
}

static void inspect(App *a, int turn, int node) {
    if (turn < 0) { notice(a,"Send a message to start a swarm."); return; }
    a->turn = turn;
    a->node = node;
    show(a,DETAILS);
}

int options(App *a) {
    switch (a->dialog) {
    case SWITCH: return count(get(a->state,"projects"))+1;
    case LEAD: return a->providers->len;
    case SETTINGS: return 5;
    case DELETE_TODO: return 2;
    case POLICY: return 3+a->providers->len;
    default: return 0;
    }
}

static void select_project(App *a, int i) {
    command(a,"select",NULL,i);
    a->focus = CHAT;
    show(a,NONE);
}

const char *policies[] = {"ask","off","auto"};

static void choose(App *a) {
    int i = a->choice;
    switch (a->dialog) {
    case ADD_TODO: case EDIT_TODO: {
        g_autofree char *value=g_strdup(a->field.text->str);
        if (!*g_strstrip(value)) { notice(a,"Enter a to-do."); return; }
        bool add=a->dialog==ADD_TODO;
        if (add) a->project_row=count(todos(a));
        command(a,add?"todo.add":"todo.edit",value,a->project_row);
        if (!showing(a,PROJECTS)) notice(a,"Saved to project to-dos · F2 to view");
        break;
    }
    case DELETE_TODO:
        if (i==1) command(a,"todo.delete",NULL,a->project_row);
        break;
    case OPEN: command(a,"open",a->field.text->str,0); a->focus=CHAT; break;
    case SWITCH:
        if (i == options(a)-1) show(a,OPEN);
        else select_project(a,i);
        return;
    case LEAD: command(a,"lead",str(provider(a,i),"key"),0); break;
    case SETTINGS:
        if (i == 0) show(a,POLICY);
        if (i == 1) command(a,"xp",NULL,0);
        if (i == 2) show(a,SKILL);
        if (i == 3) { command(a,"refresh",NULL,0); show(a,NONE); }
        if (i == 4) command(a,"isolate",NULL,0);
        return;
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
    if (!a->sending && draft(a)->text->len) {
        a->sending = true;
        command(a,"send",draft(a)->text->str,0);
    }
}

static void page_scroll(App *a, int delta) {
    if (!g_queue_is_empty(a->permissions)) a->permission_scroll = MAX(0,a->permission_scroll+delta);
    else if (a->dialog) a->detail_scroll = MAX(0,a->detail_scroll+delta);
    else a->chat_scroll = MAX(0,a->chat_scroll-delta);
}

static void mouse(App *a) {
    MEVENT m;
    if (getmouse(&m)!=OK) return;
    if (m.bstate & (BUTTON4_PRESSED | BUTTON5_PRESSED)) {
        page_scroll(a,(m.bstate & BUTTON4_PRESSED) ? -3 : 3);
        return;
    }
    if (!g_queue_is_empty(a->permissions)) return;
    for (int j=(int)a->hits->len-1; j>=0; --j) {
        Hit h = g_array_index(a->hits,Hit,j);
        if (m.x<h.x || m.x>=h.x+h.width || m.y<h.y || m.y>=h.y+h.height) continue;
        int i = h.index;
        switch (h.key) {
        case HIT_TODO: case HIT_EDIT:
            a->project_row=i;
            if (h.key==HIT_EDIT) show(a,EDIT_TODO);
            else command(a,"todo.toggle",NULL,i);
            break;
        case HIT_PROJECT: select_project(a,i); break;
        case HIT_JOB: inspect(a,count(turns(a))-1,i); break;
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

void input(App *a, wint_t key, bool special) {
    if (special && key == PASTE_END) { a->paste=false; return; }
    if (special && key == PASTE_START) { a->paste=true; return; }
    if (!a->paste && !special && key == 17) { a->quit=true; return; }
    if (!a->state || COLS < 38 || LINES < 17 || (special && key == KEY_RESIZE)) return;
    if (a->paste || (!special && key >= 128)) {
        Editor *e = active_editor(a);
        if (e && !special && g_queue_is_empty(a->permissions))
            insert(e,key == '\r' ? '\n' : key == '\t' ? ' ' : key);
        return;
    }
    int k = key == KEY_ENTER ? '\r' : (int)key;
    if (k == KEY_MOUSE) { mouse(a); return; }
    if (k == KEY_PPAGE || k == KEY_NPAGE) {
        page_scroll(a,(k==KEY_PPAGE ? -1 : 1)*MAX(1,LINES/2)); return;
    }
    Json *request = g_queue_peek_head(a->permissions);
    if (request) {
        if (k == 25 || k == 27) command(a,"permission", k == 25 ? "yes":"no",num(request,"token"));
        return;
    }
    if (k == 27) {
        if (a->dialog == DETAILS) command(a,"cancel_ask",NULL,0);
        if (a->dialog) show(a,NONE);
        else a->focus=CHAT;
        return;
    }
    bool down = k==KEY_DOWN || k=='j', up = k==KEY_UP || k=='k';
    if (a->dialog) {
        int n = options(a);
        if (n && k == KEY_HOME) a->choice = 0;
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
    case '\t': case KEY_BTAB:
        a->focus=(a->focus+(k=='\t'?1:2))%3;
        if (a->focus == PROJECTS) a->project_row=initial_row(a);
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
    case 2: a->hide_left=a->hide_right=!(a->hide_left || a->hide_right); a->focus=CHAT; return;
    case 7: inspect(a,count(turns(a))-1,-1); return;
    case 14: show(a,OPEN); return;
    case 15: show(a,SWITCH); return;
    case 16: show(a,LEAD); return;
    case 18: a->focus=SWARM; a->swarm_row=MIN(nrows(a)-1,1+(int)a->branches->len); return;
    case 20: show(a,ADD_TODO); return;
    case 24: command(a,"cancel",NULL,0); return;
    }
    if (a->focus == CHAT) {
        if (k=='\r') send_prompt(a);
        else if (!a->sending) edit(draft(a),k);
    } else if (a->focus == PROJECTS) {
        int n=left_rows(a), items=count(todos(a));
        if (up || down) a->project_row=(a->project_row+(up?n-1:1))%n;
        else if (k==KEY_HOME) a->project_row=0;
        else if (k==KEY_END) a->project_row=n-1;
        else if (k=='+') show(a,ADD_TODO);
        else if (a->project_row<items) {
            if (k=='\r' || k==' ') command(a,"todo.toggle",NULL,a->project_row);
            if (k=='e') show(a,EDIT_TODO);
            if (k=='d') show(a,DELETE_TODO);
        } else if (k=='\r') select_project(a,a->project_row-items);
    } else {
        int n = nrows(a), row = a->swarm_row, jobs = a->branches->len;
        if (up || down) a->swarm_row=(row+(up?n-1:1))%n;
        else if (row > jobs) {
            if (k=='+' || k=='=' || k=='-' || k==' ' || k=='\r')
                slot(a,row-jobs-1,k=='-' ? -1 : k=='+' || k=='=' ? 1 : 0);
        } else if (k=='\r') inspect(a,count(turns(a))-1,row ? branch(a,row-1).index : -1);
        else if (row && k==' ') fold(a,row-1,0);
        else if (row && (k=='h' || k==KEY_LEFT)) fold(a,row-1,-1);
        else if (row && (k=='l' || k==KEY_RIGHT)) fold(a,row-1,1);
    }
}
