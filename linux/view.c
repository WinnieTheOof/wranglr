#include "ui.h"
#include <stdarg.h>
#include <string.h>

enum { BASE, SIDE, SELECTED, FIELD };
static int cursor_y, cursor_x;

void palette(void) {
    if (!has_colors()) return;
    start_color();
    use_default_colors();
    int rich[] = {0, 255, 246, 216, 115, 111, 210, 141, 234};
    int basic[] = {0, COLOR_WHITE, COLOR_WHITE, COLOR_YELLOW, COLOR_GREEN, COLOR_CYAN,
                   COLOR_RED, COLOR_MAGENTA, COLOR_BLACK};
    int bg[] = {234,235,237,236};
    bool full = COLORS >= 256;
    for (int b=0; b<4; ++b)
        for (int i=TEXT; i<=COAL; ++i)
            init_pair(i+b*COAL, full ? rich[i] : basic[i], full ? bg[b] : -1);
    init_pair(SEND+4*COAL, COLOR_BLACK, full ? 216 : COLOR_YELLOW);
    init_pair(BAR+4*COAL, COLOR_BLACK, full ? 115 : COLOR_GREEN);
}

static void style(int fg, int bg) {
    int color = fg & 255;
    int pair = color > COAL ? color+4*COAL : color+bg*COAL;
    attrset((fg & A_BOLD) | COLOR_PAIR(pair) | (COLORS<256 && bg==SELECTED ? A_REVERSE:0));
}

static void fill(int y, int x, int h, int w, int bg) {
    style(TEXT,bg);
    for (int i=0; i<h; ++i) mvhline(y+i,x,' ',w);
}

/* Never pass terminal control bytes from a provider to curses. */
static void put(int y, int x, int w, int fg, int bg, const char *s) {
    if (y<0 || y>=LINES || x<0 || x>=COLS || w<=0) return;
    style(fg,bg);
    move(y,x);
    w = MIN(w,COLS-x);
    const char *start = s;
    while (*s) {
        gunichar ch = g_utf8_get_char(s);
        int n = wcwidth(ch);
        if (n>w) break;
        if (n<0 || g_unichar_iscntrl(ch)) {
            if (s>start) addnstr(start,s-start);
            if (!w) return;
            addch(' ');
            --w;
            start = g_utf8_next_char(s);
        } else w -= n;
        s = g_utf8_next_char(s);
    }
    if (s>start) addnstr(start,s-start);
}

static void label(int y, int x, int width, int fg, int bg, const char *fmt, ...) G_GNUC_PRINTF(6,7);
static void label(int y, int x, int width, int fg, int bg, const char *fmt, ...) {
    va_list ap;
    va_start(ap,fmt);
    g_autofree char *s = g_strdup_vprintf(fmt,ap);
    va_end(ap);
    put(y,x,width,fg,bg,s);
}

static void rule(int y, int x, int width, int fg, int bg) {
    style(fg,bg);
    mvhline_set(y,x,WACS_HLINE,width);
}

static void hit(App *a, int y, int x, int h, int w, int key, int index) {
    Hit item = {y,x,h,w,key,index};
    g_array_append_val(a->hits,item);
}

static const char *name(App *a, const char *key) {
    for (guint i=0; i<a->providers->len; ++i)
        if (eq(key,str(provider(a,i),"key"))) return str(provider(a,i),"label");
    return key;
}

static const char *provider_model(App *a, const char *key) {
    for (guint i=0; i<a->providers->len; ++i)
        if (eq(key,str(provider(a,i),"key"))) return str(provider(a,i),"model");
    return "";
}

static const char *node_model(App *a, Json *node, const char *key) {
    const char *m = str(node,"model");
    return *m ? m : provider_model(a,key);
}

static bool has_nonspace(const char *s) {
    while (*s) {
        if (!g_unichar_isspace(g_utf8_get_char(s))) return true;
        s = g_utf8_next_char(s);
    }
    return false;
}

static char *single_line(const char *s) {
    GString *out = g_string_new(NULL);
    bool space = false;
    for (; *s; s = g_utf8_next_char(s)) {
        gunichar ch = g_utf8_get_char(s);
        if (g_unichar_isspace(ch)) {
            if (out->len && !space) { g_string_append_c(out,' '); space = true; }
        } else {
            char bytes[8];
            int n = g_unichar_to_utf8(ch,bytes);
            g_string_append_len(out,bytes,n);
            space = false;
        }
    }
    return g_string_free(out,FALSE);
}

static int tint(const char *key) {
    return eq(key,"codex") ? GREEN : eq(key,"claude") ? GOLD : LILAC;
}

static int status_color(Json *o) {
    const char *s = str(o,"status");
    return eq(s,"done") ? GREEN : !num(o,"ended") ? GOLD : RED;
}

static char *status(Json *o) {
    const char *s = str(o,"status");
    if (!num(o,"started")) return g_strdup("· Queued");
    time_t end = num(o,"ended");
    int seconds = MAX(0,(end ? end : time(NULL))-num(o,"started"));
    g_autofree char *text = g_strdup(s);
    if (*text) text[0] = g_ascii_toupper(text[0]);
    return g_strdup_printf("%s %s  %ds",eq(s,"done") ? "✓" : num(o,"ended") ? "×" : "●",text,seconds);
}

typedef struct { char *s; int fg, indent, index; } Line;
static void release_line(gpointer ptr) { g_free(((Line *)ptr)->s); }
static GArray *lines_new(void) {
    GArray *lines = g_array_new(FALSE,FALSE,sizeof(Line));
    g_array_set_clear_func(lines,release_line);
    return lines;
}
static void append(GArray *lines, int fg, int indent, int index, char *s) {
    Line line = {s,fg,indent,index};
    g_array_append_val(lines,line);
}

static void wrap_indexed(GArray *lines, int width, int fg, int indent, int index, const char *s) {
    width = MAX(2,width-indent);
    do {
        const char *p=s, *space=NULL;
        int cells=0;
        while (*p && *p!='\n') {
            int n=wcwidth(g_utf8_get_char(p));
            if (cells+(n<0?1:n)>width) break;
            if (*p==' ') space=p;
            cells+=n<0?1:n;
            p=g_utf8_next_char(p);
        }
        if (*p && *p!='\n' && *p!=' ' && space && space>s) p=space;
        append(lines,fg,indent,index,g_strndup(s,p-s));
        s=(*p=='\n' || *p==' ') ? p+1 : p;
    } while (*s);
}

static void wrap(GArray *lines, int width, int fg, int indent, const char *s) {
    wrap_indexed(lines,width,fg,indent,-1,s);
}

static void display_lines(App *a, GArray *lines, int y, int x, int h, int w, int bg, int *offset, bool bottom) {
    int max = MAX(0,(int)lines->len-h);
    *offset = CLAMP(*offset,0,max);
    int first = bottom ? max-*offset : *offset;
    if (bottom) y += MAX(0,h-(int)lines->len);
    for (int i=0; i<h && i+first<(int)lines->len; ++i) {
        Line l = g_array_index(lines,Line,first+i);
        put(y+i,x+l.indent,w-l.indent,l.fg,bg,l.s);
        if (l.index>=0) hit(a,y+i,x,1,w,HIT_TURN,l.index);
    }
}

/* Editor positions are byte offsets. Layout and the cursor use terminal cells. */
static int editor_rows(Editor *e, int w) {
    if (w < 1) return 1;
    int row = 1, col = 0;
    const char *s = e->text->str;
    for (;;) {
        int n = *s ? wcwidth(g_utf8_get_char(s)) : 0;
        if (n < 0) n = 0;
        if (col >= w || col + n > w) { ++row; col = 0; }
        if (!*s) break;
        if (*s == '\n') { ++row; col = 0; }
        else col += n;
        s = g_utf8_next_char(s);
    }
    return row;
}

static void editor(Editor *e, int y, int x, int h, int w, bool focus, const char *empty) {
    int row=0, col=0, cy=0, cx=0;
    const char *s=e->text->str, *start=s;
    g_autoptr(GPtrArray) rows = g_ptr_array_new_with_free_func(g_free);
    for (;;) {
        int n = *s ? wcwidth(g_utf8_get_char(s)) : 0;
        if (col>=w || col+n>w) {
            g_ptr_array_add(rows,g_strndup(start,s-start));
            start=s; ++row; col=0;
        }
        if ((size_t)(s-e->text->str)==e->pos) { cy=row; cx=col; }
        if (!*s) break;
        if (*s=='\n') {
            g_ptr_array_add(rows,g_strndup(start,s-start));
            start=s+1; ++row; col=0;
        } else col+=MAX(0,n);
        s=g_utf8_next_char(s);
    }
    g_ptr_array_add(rows,g_strdup(start));
    int first=MAX(0,cy-h+1);
    for (int i=0; i<h && first+i<(int)rows->len; ++i)
        put(y+i,x,w,TEXT,FIELD,g_ptr_array_index(rows,first+i));
    if (!e->text->len) put(y,x,w,DIM,FIELD,empty);
    if (focus) { cursor_y=y+cy-first; cursor_x=x+cx; }
}

static void projects(App *a, int w) {
    bool focus=a->focus==PROJECTS;
    fill(0,0,LINES-1,w,SIDE);
    put(1,2,2,GOLD,SIDE,"◥◣");
    put(1,5,w-6,TEXT|A_BOLD,SIDE,"Wranglr");
    hit(a,0,0,3,w,KEY_F(2),0);
    rule(3,0,w,focus?GOLD:DIM,SIDE);
    Json *list=get(a->state,"projects"), *items=global_todos(a);
    int n=count(items), done=0, cursor=focus?a->project_row:-1;
    int top=7, height=LINES-top-4, row=0, bottom=0;
    // Give each item up to two lines. Keep projects below the checklist.
    g_autoptr(GArray) lines=lines_new();
    for (int i=0; i<n; ++i) {
        Json *item=at(items,i);
        int start=lines->len;
        done+=num(item,"done");
        wrap(lines,w-7,num(item,"done")?DIM:TEXT,0,str(item,"text"));
        if ((int)lines->len>start+2) g_array_set_size(lines,start+2);
        for (int j=start; j<(int)lines->len; ++j)
            g_array_index(lines,Line,j).index=i;
        if (i==cursor) bottom=lines->len;
    }
    int heading=MAX(1,(int)lines->len)+1;
    int step=heading+2+count(list)*2<=height ? 2:1;
    if (cursor>=n) bottom=heading+3+(cursor-n)*step;
    int scroll=MAX(0,bottom-height);
    put(5,2,6,focus?GOLD:DIM,SIDE,"TODAY");
    if (n) label(5,8,w-15,done==n?GREEN:DIM,SIDE,"%d/%d",done,n);
    put(5,w-7,5,DIM,SIDE,"+  ^T");
    hit(a,5,0,1,w,HIT_ADD_GLOBAL_TODO,0);
    if (!n && !scroll) {
        put(top,2,w-4,DIM,SIDE,"+ Add Today item");
        hit(a,top,0,1,w,HIT_ADD_GLOBAL_TODO,0);
    }
    for (row=scroll; row<(int)lines->len && row<scroll+height; ++row) {
        Line l=g_array_index(lines,Line,row);
        int y=top+row-scroll, i=l.index, bg=i==cursor?SELECTED:SIDE;
        fill(y,1,1,w-2,bg);
        if (!row || g_array_index(lines,Line,row-1).index!=i) {
            bool complete=num(at(items,i),"done");
            put(y,2,1,complete?GREEN:DIM,bg,complete?"✓":"○");
            put(y,w-2,1,DIM,bg,"⋯");
        }
        put(y,4,w-7,l.fg,bg,l.s);
        hit(a,y,0,1,w,HIT_GLOBAL_TODO,i);
        hit(a,y,w-3,1,3,HIT_GLOBAL_EDIT,i);
    }
    int title_y=top+heading-scroll;
    if (title_y>=top && title_y<top+height) {
        put(title_y,2,w-4,DIM,SIDE,"PROJECTS");
        put(title_y,w-5,3,DIM,SIDE,"^O");
        hit(a,title_y,0,1,w,15,0);
    }
    for (int i=0; i<count(list); ++i) {
        int y=title_y+2+i*step;
        if (y<top || y>=top+height) continue;
        Json *p=at(list,i);
        int bg=(focus ? n+i==cursor : i==a->selected)?SELECTED:SIDE;
        fill(y,1,1,w-2,bg);
        put(y,2,1,num(p,"active")?GREEN:i==a->selected?GOLD:DIM,bg,
            num(p,"active")?"●":i==a->selected?"◆":"◇");
        put(y,4,w-7,i==a->selected?TEXT|A_BOLD:DIM,bg,str(p,"name"));
        if (num(p,"unread")) put(y,w-3,1,BLUE,bg,"●");
        hit(a,y,0,1,w,HIT_PROJECT,i);
    }
    if (title_y+2+(count(list)-1)*step>=top+height || title_y<top) {
        put(LINES-3,2,w-4,DIM,SIDE,"All projects     ^O");
        hit(a,LINES-3,0,1,w,15,0);
    } else {
        put(LINES-3,2,w-4,DIM,SIDE,"+ Open project   ^N");
        hit(a,LINES-3,0,1,w,14,0);
    }
}

static int task_count(Json *turn) {
    Json *jobs=get(turn,"jobs");
    int n=count(jobs);
    for (int i=0; i<count(jobs); ++i) n+=count(get(at(jobs,i),"children"));
    return n;
}

static int done_task_count(Json *turn) {
    Json *jobs=get(turn,"jobs");
    int n=0;
    for (int i=0; i<count(jobs); ++i) {
        Json *job=at(jobs,i);
        if (num(job,"ended")) ++n;
        Json *children=get(job,"children");
        for (int j=0; j<count(children); ++j)
            if (num(at(children,j),"ended")) ++n;
    }
    return n;
}

static const char *strip_activity_time(const char *ev) {
    if (!ev) return "";
    if (strlen(ev)>=10 && ev[2]==':' && ev[5]==':' && ev[8]==' ' && ev[9]==' ')
        return ev+10;
    return ev;
}

static int activity_color(const char *ev, bool latest) {
    if (!latest) return DIM;
    const char *body=strip_activity_time(ev);
    if (g_str_has_prefix(body,"? ") || g_str_has_prefix(body,"◎ ")) return GOLD;
    if (g_str_has_prefix(body,"× ")) return RED;
    if (g_str_has_prefix(body,"✓ ")) return GREEN;
    return BLUE;
}

static void append_job_progress(Json *job, int turn_index, GArray *lines, int width, int depth) {
    const char *st=str(job,"status");
    bool ended=num(job,"ended")!=0;
    time_t started=num(job,"started");
    time_t end=num(job,"ended");
    int secs=started ? (int)MAX(0,(end ? end : time(NULL))-started) : 0;
    const char *glyph=eq(st,"done") ? "✓"
                    : (eq(st,"failed") || eq(st,"stopped")) ? "×"
                    : eq(st,"approval") ? "?"
                    : !started ? "·" : "▶";
    int fg=eq(st,"done") ? GREEN
         : (eq(st,"failed") || eq(st,"stopped")) ? RED
         : eq(st,"approval") ? (GOLD|A_BOLD)
         : !started ? DIM : BLUE;
    const char *prefix=depth>0 ? "↳ " : "";
    const char *prov=str(job,"provider");
    const char *title=str(job,"title");
    Json *events=get(job,"activity");
    const char *raw_ev=count(events) ? json_object_get_string(at(events,count(events)-1)) : NULL;
    const char *ev=strip_activity_time(raw_ev);
    g_autofree char *line=NULL;
    if (ended) {
        if (eq(st,"done"))
            line=g_strdup_printf("%s%s @%s · %s  (%ds)",prefix,glyph,prov,title,secs);
        else
            line=g_strdup_printf("%s%s @%s · %s  (%ds)  %s",prefix,glyph,prov,title,secs,st);
    } else if (!started) {
        line=g_strdup_printf("%s%s @%s · %s  queued",prefix,glyph,prov,title);
    } else if (eq(st,"approval")) {
        line=g_strdup_printf("%s%s @%s · %s  (%ds)  waiting for approval",prefix,glyph,prov,title,secs);
    } else if (*ev) {
        line=g_strdup_printf("%s%s @%s · %s  (%ds)  %s",prefix,glyph,prov,title,secs,ev);
    } else {
        line=g_strdup_printf("%s%s @%s · %s  (%ds)  %s…",prefix,glyph,prov,title,secs,*st ? st : "working");
    }
    wrap_indexed(lines,width,fg,2+MIN(depth,2)*2,turn_index,line);
    Json *children=get(job,"children");
    for (int i=0; i<count(children); ++i)
        append_job_progress(at(children,i),turn_index,lines,width,depth+1);
}

static void live_progress(Json *turn, int turn_index, GArray *lines, int width) {
    Json *jobs=get(turn,"jobs");
    int njobs=count(jobs);
    if (njobs>0) {
        int done_top=0;
        for (int i=0; i<njobs; ++i)
            if (eq(str(at(jobs,i),"status"),"done")) ++done_top;
        int skip_done=done_top>4 ? done_top-4 : 0;
        if (skip_done>0) {
            g_autofree char *summary=g_strdup_printf("✓ %d earlier task%s completed",
                                                     skip_done,skip_done==1 ? "" : "s");
            wrap_indexed(lines,width,DIM,2,turn_index,summary);
        }
        int skipped=0;
        for (int i=0; i<njobs; ++i) {
            Json *job=at(jobs,i);
            if (eq(str(job,"status"),"done") && skipped<skip_done) {
                ++skipped;
                continue;
            }
            append_job_progress(job,turn_index,lines,width,0);
        }
    }
    Json *events=get(turn,"activity");
    int nevents=count(events);
    int keep=(njobs>0 && eq(str(turn,"status"),"working")) ? 2 : 4;
    int start=MAX(0,nevents-keep);
    for (int i=start; i<nevents; ++i) {
        const char *ev=json_object_get_string(at(events,i));
        if (!ev || !*ev) continue;
        wrap_indexed(lines,width,activity_color(ev,i==nevents-1),2,turn_index,ev);
    }
    if (!njobs && !nevents) {
        g_autofree char *wait=g_strdup_printf("… Starting @%s",str(turn,"lead"));
        wrap_indexed(lines,width,DIM,2,turn_index,wait);
    }
}

static const char *recent_activity(Json *node) {
    Json *events=get(node,"activity");
    const char *recent=count(events)?json_object_get_string(at(events,count(events)-1)):NULL;
    Json *jobs=get(node,"jobs");
    if (!jobs) jobs=get(node,"children");
    for (int i=0; i<count(jobs); ++i) {
        Json *job=at(jobs,i);
        if (num(job,"ended")) continue;
        const char *last=recent_activity(job);
        if (last && (!recent || strcmp(last,recent)>0)) recent=last;
    }
    return recent;
}

static void exchanges(Json *turn, GArray *lines, int width) {
    Json *instructions=get(turn,"steering"), *answers=get(turn,"clarifications");
    for (int i=0; i<count(instructions); ++i) {
        g_autofree char *line=g_strdup_printf("↳ Steer · %s",json_object_get_string(at(instructions,i)));
        wrap(lines,width,BLUE,2,line);
    }
    for (int i=0; i<count(answers); ++i) {
        Json *item=at(answers,i);
        g_autofree char *q=g_strdup_printf("◆ %s",str(item,"question"));
        g_autofree char *reply=g_strdup_printf("↳ %s",str(item,"answer"));
        wrap(lines,width,GOLD,2,q);
        wrap(lines,width,BLUE,2,reply);
    }
    if (*str(turn,"question") && !num(turn,"ended")) {
        wrap(lines,width,GOLD|A_BOLD,2,str(turn,"question"));
        append(lines,BLUE,2,-1,g_strdup_printf("/answer #%d text",num(turn,"id")));
    }
    if (*str(turn,"review_report")) {
        g_autofree char *rev=g_strdup_printf("✓ Review · %s",str(turn,"review_report"));
        wrap(lines,width,GREEN,2,rev);
    }
}

static void project_todo_drawer(App *a, int y, int x, int h, int w, int pad) {
    bool focus = a->focus == PROJECT_TODOS;
    Json *items = todos(a);
    int n = count(items), done = 0;
    for (int i = 0; i < n; ++i) done += num(at(items,i),"done");
    fill(y,x+1,h,w-2,SIDE);
    rule(y,x+1,w-2,focus?GOLD:DIM,SIDE);
    int left = x + pad, width = w - 2*pad;
    put(y+1,left,13,focus?GOLD|A_BOLD:DIM,SIDE,"PROJECT TO-DO");
    if (n) label(y+1,left+14,MAX(0,width-26),done==n?GREEN:DIM,SIDE,"%d/%d",done,n);
    int add_x = x + w - pad - 10;
    put(y+1,add_x,5,focus?GOLD:DIM,SIDE,"+ Add");
    put(y+1,x+w-pad-3,3,DIM,SIDE,"×F6");
    hit(a,y+1,x+1,1,w-2,HIT_TOGGLE_PROJECT_TODOS,0);
    hit(a,y+1,add_x-1,1,7,HIT_ADD_PROJECT_TODO,0);
    int area = h - 2;
    if (!n) {
        put(y+2,left,width,DIM,SIDE,"+ Add a project to-do");
        hit(a,y+2,x+1,1,w-2,HIT_ADD_PROJECT_TODO,0);
        return;
    }
    int cursor = CLAMP(a->project_todo_row,0,n-1);
    int first = MAX(0,cursor-area+1);
    for (int i=0; i<area && first+i<n; ++i) {
        int idx = first + i, ry = y + 2 + i;
        Json *item = at(items,idx);
        bool complete = num(item,"done");
        int bg = focus && idx==cursor ? SELECTED : SIDE;
        fill(ry,x+1,1,w-2,bg);
        put(ry,left,1,complete?GREEN:DIM,bg,complete?"✓":"○");
        put(ry,left+2,MAX(1,width-5),complete?DIM:TEXT,bg,str(item,"text"));
        put(ry,x+w-pad-1,1,DIM,bg,"⋯");
        hit(a,ry,x+1,1,w-2,HIT_PROJECT_TODO,idx);
        hit(a,ry,x+w-pad-2,1,3,HIT_PROJECT_TODO_EDIT,idx);
    }
}

static void queue_strip(App *a, int y, int x, int w, int pad) {
    Json *q = queue_items(a);
    int n = count(q);
    if (!n) return;
    int left = x + pad, width = w - 2*pad;
    fill(y,x+1,1,w-2,SIDE);
    g_autofree char *head = g_strdup_printf("Queued (%d)",n);
    int hlen = (int)strlen(head);
    put(y,left,MIN(hlen,width),GOLD|A_BOLD,SIDE,head);
    const char *first = json_object_get_string(at(q,0));
    g_autofree char *preview = single_line(first ? first : "");
    if (width > hlen + 8)
        label(y,left+hlen,width-hlen-5,DIM,SIDE," · %s",preview);
    if (width > hlen + 5)
        put(y,x+w-pad-4,4,DIM,SIDE,"^T q");
    hit(a,y,x+1,1,w-2,HIT_QUEUE,0);
}

static bool slash_hint_active(App *a) {
    if (a->focus != CHAT || a->dialog || !count(a->commands)) return false;
    const char *d = draft(a)->text->str;
    return d[0] == '/' && d[1] != '/' && !strchr(d, '\n');
}

static void command_strip(App *a, int y, int x, int w, int pad) {
    const char *d = draft(a)->text->str;
    const char *sp = strchr(d, ' ');
    g_autofree char *prefix = g_utf8_casefold(d, sp ? (gssize)(sp - d) : -1);
    int left = x + pad, width = w - 2*pad;
    fill(y, x+1, 1, w-2, SIDE);
    int col = left, shown = 0, limit = x + w - pad - 13;
    for (int i = 0; i < count(a->commands) && shown < 4 && col < limit; ++i) {
        Json *c = at(a->commands, i);
        g_autofree char *cname = g_utf8_casefold(str(c, "cmd"), -1);
        bool hit_cmd = sp ? eq(cname, prefix) : g_str_has_prefix(cname, prefix);
        if (!hit_cmd) continue;
        const char *u = str(c, "usage");
        if (shown && col + 3 < limit) {
            put(y, col, 3, DIM, SIDE, " · ");
            col += 3;
        }
        int ulen = (int)g_utf8_strlen(u, -1);
        int take = MIN(ulen, limit - col);
        if (take <= 0) break;
        put(y, col, take, (shown == 0 ? GOLD|A_BOLD : BLUE), SIDE, u);
        col += take;
        ++shown;
    }
    if (!shown) put(y, left, MAX(0, width - 13), DIM, SIDE, "No matching command · /help");
    if (width > 14) put(y, x + w - pad - 12, 12, DIM, SIDE, "Tab ↹  ^K");
}

static void conversation(App *a, int x, int w) {
    Json *t=focused_turn(a), *pending=NULL;
    int active=0;
    for (int i=0; i<count(turns(a)); ++i) {
        Json *item=at(turns(a),i);
        if (num(item,"ended")) continue;
        ++active;
        if (*str(item,"question") && (!pending || item==t)) pending=item;
    }
    int pad=w>=56?3:2, width=w-2*pad, left=x+pad;
    a->composer_width = width;
    int top=4;
    int qn = count(queue_items(a));
    int qrows = qn > 0 ? 1 : 0;
    int crows = slash_hint_active(a) ? 1 : 0;
    int strip_rows = qrows + crows;
    int min_h = LINES < 24 ? 2 : 3;
    int max_h = MIN(8, MAX(2, (LINES - 10) / 3));
    int eh = CLAMP(editor_rows(draft(a), width), min_h, max_h);
    int min_chat = LINES < 22 ? 2 : 4;
    int drawer_h = 0;
    if (a->show_project_todos) {
        int tn = count(todos(a));
        int want_drawer = 2 + CLAMP(tn, 1, 5);
        int avail = (LINES - 5 - eh - strip_rows) - top - 1 - min_chat;
        if (avail < 3 && eh > 2) {
            int take = MIN(eh - 2, 3 - avail);
            eh -= take;
            avail += take;
        }
        drawer_h = CLAMP(want_drawer, 0, MAX(0, avail));
        if (drawer_h < 3) drawer_h = 0;
    } else {
        int max_eh = (LINES - 5 - strip_rows) - top - 1 - min_chat;
        if (eh > max_eh) eh = MAX(2, max_eh);
    }
    int box = LINES - eh - 5;
    int cy = crows ? box - 1 : box;
    int qy = qrows ? cy - 1 : cy;
    int drawer_y = drawer_h ? qy - drawer_h : qy;
    int h = MAX(1, drawer_y - top - 1);
    label(1,left,width-(t?16:0),TEXT|A_BOLD,BASE,"%s  ▾",str(current(a),"name"));
    if (t && active>1) {
        label(1,x+w-pad-15,15,GOLD,BASE,"● %d active",active);
    } else if (t) {
        g_autofree char *summary=status(t);
        put(1,x+w-pad-15,15,status_color(t),BASE,summary);
    } else {
        bool ready=false;
        for (guint i=0; i<a->providers->len; ++i) {
            Json *p=provider(a,i);
            if (eq(str(p,"key"),lead(a))) ready=num(p,"installed");
        }
        put(1,x+w-pad-13,13,ready?GREEN:RED,BASE,ready?"● Ready":"○ Missing CLI");
    }
    put(2,left,width-(t && num(a->state,"xp")?17:0),DIM,BASE,str(current(a),"path"));
    rule(3,x,w,DIM,BASE);
    hit(a,0,x,3,w,15,0);
    hit(a,4,x,LINES-5,w,HIT_CHAT,0);
    if (!t) {
        int y=top+MAX(0,(h-4)/2);
        put(y,left,width,GOLD|A_BOLD,BASE,"◥◣  Wranglr");
        put(y+1,left,width,TEXT,BASE,"What should the team tackle?");
        if (h>3) put(y+3,left,width,DIM,BASE,"^P Lead    ^R Workers    /help Commands");
    } else {
        g_autoptr(GArray) lines=lines_new();
        int xp=0;
        for (int i=0; i<count(turns(a)); ++i) {
            Json *turn=at(turns(a),i);
            time_t stamp=num(turn,"started");
            char when[16];
            strftime(when,sizeof when,"%H:%M",localtime(&stamp));
            if (i) append(lines,DIM,0,-1,g_strdup(""));
            append(lines,BLUE|A_BOLD,0,i,g_strdup_printf("You   %s   ·  #%d",when,num(turn,"id")));
            wrap(lines,width,TEXT,2,str(turn,"request"));
            exchanges(turn,lines,width);
            append(lines,DIM,0,-1,g_strdup(""));
            if (num(turn,"goal")) {
                int gr = num(turn,"goal_round");
                if (!num(turn,"ended") && gr > 0)
                    append(lines,GOLD|A_BOLD,0,-1,g_strdup_printf("◆ %s   ·  ◎ Goal r%d",name(a,str(turn,"lead")),gr));
                else
                    append(lines,GOLD|A_BOLD,0,-1,g_strdup_printf("◆ %s   ·  ◎ Goal",name(a,str(turn,"lead"))));
            } else {
                append(lines,GOLD|A_BOLD,0,-1,g_strdup_printf("◆ %s   ·  Orchestrator",name(a,str(turn,"lead"))));
            }
            if (*str(turn,"reply"))
                wrap(lines,width,eq(str(turn,"status"),"failed")?RED:TEXT,2,str(turn,"reply"));
            if (!num(turn,"ended"))
                live_progress(turn,i,lines,width);
            int jobs=task_count(turn);
            int done_jobs=done_task_count(turn);
            if (jobs && eq(str(turn,"status"),"done")) xp+=10;
            if (jobs || !num(turn,"ended") || *str(turn,"handoff_from")) {
                g_autofree char *summary=status(turn);
                if (jobs && !num(turn,"ended"))
                    append(lines,status_color(turn),2,i,g_strdup_printf("%s   %d/%d task%s  ›",
                           summary,done_jobs,jobs,jobs==1?"":"s"));
                else
                    append(lines,status_color(turn),2,i,g_strdup_printf("%s   %d task%s  ›",
                           summary,jobs,jobs==1?"":"s"));
            }
        }
        if (num(a->state,"xp"))
            label(2,x+w-pad-17,17,LILAC,BASE,"   Lv %d  ·  %d XP",xp/50+1,xp);
        display_lines(a,lines,top,left,h,width,BASE,&a->chat_scroll,true);
        if (a->chat_scroll) put(drawer_y-1,left,width,GOLD,BASE,"↓  PgDn to latest");
    }
    if (drawer_h) project_todo_drawer(a,drawer_y,x,drawer_h,w,pad);
    if (qrows) queue_strip(a,qy,x,w,pad);
    if (crows) command_strip(a,cy,x,w,pad);
    bool focus=a->focus==CHAT, busy=active>0;
    const char *text=draft(a)->text->str;
    bool can_send=has_nonspace(text);
    while (*text && g_unichar_isspace(g_utf8_get_char(text))) text=g_utf8_next_char(text);
    fill(box,x+1,eh+3,w-2,FIELD);
    rule(box,x+1,w-2,focus?GOLD:DIM,FIELD);
    rule(box+eh+2,x+1,w-2,focus?GOLD:DIM,FIELD);
    bool answering=pending && pending==t;
    editor(draft(a),box+1,left,eh,width,focus,answering?"Answer the orchestrator…":"Message the orchestrator…");
    if (pending)
        label(box+eh+1,left,width-10,GOLD,FIELD,"? /answer #%d  ·  %s",num(pending,"id"),str(pending,"question"));
    else
        label(box+eh+1,left,width-10,tint(lead(a)),FIELD,"◆ %s ▾%s",name(a,lead(a)),width>38?"   ·  Brief replies":"");
    const char *btn = !busy ? " Send ↵  " : !can_send ? " Stop ^X " :
                      *text=='/' ? " Run ↵   " : answering ? " Reply ↵ " : " Queue ↵ ";
    int btn_style = (busy && !can_send ? BAR : SEND) | A_BOLD;
    put(box+eh+1,x+w-pad-9,9,btn_style,FIELD,btn);
    hit(a,box+eh+1,left,1,width-10,16,0);
    hit(a,box+eh+1,x+w-pad-9,1,9,(busy && !can_send)?24:HIT_CHAT,1);
}

static void percent(Json *p, const char *key, int y, int x, int bg) {
    Json *value=get(p,key);
    double n=json_object_get_double(value);
    if (!value) put(y,x,4,DIM,bg,"   —");
    else if (n>0 && n<1) put(y,x,4,RED,bg," <1%");
    else label(y,x,4,n<=5?RED:n<20?GOLD:GREEN,bg,"%3d%%",(int)(n+0.00000001));
}

static int roster(App *a, int x, int w) {
    int jobs=a->branches->len, row=a->swarm_row-1-jobs;
    int n=MIN((int)a->providers->len,MAX(1,LINES/3-2));
    int first=MAX(0,row-n+1), top=LINES-4-n;
    put(top,x+2,w-18,row>=0 && a->focus==SWARM?GOLD:DIM,SIDE,"PROVIDERS");
    put(top,x+w-16,16,DIM,SIDE," 5h   7d    ^R");
    hit(a,top,x,1,w,18,0);
    for (int i=0; i<n; ++i) {
        Json *p=provider(a,i+first);
        int y=top+2+i, bg=a->focus==SWARM && row==i+first ? SELECTED:SIDE;
        int color=tint(str(p,"key"));
        bool installed=num(p,"installed");
        fill(y,x+1,1,w-2,bg);
        put(y,x+2,1,num(p,"blocked")?RED:installed?color:DIM,bg,
            num(p,"blocked")?"×":num(p,"busy")?"▶":num(p,"slots")?"●":"○");
        put(y,x+4,w-21,installed?TEXT:DIM,bg,str(p,"label"));
        percent(p,"five",y,x+w-17,bg);
        percent(p,"week",y,x+w-12,bg);
        if (installed) {
            put(y,x+w-6,5,DIM,bg,"−   +");
            label(y,x+w-4,1,color|A_BOLD,bg,"%d",num(p,"slots"));
        }
        hit(a,y,x+1,1,w-2,HIT_SLOT,first+i);
    }
    rule(top-2,x,w,DIM,SIDE);
    return top-2;
}

static int node_height(App *a, int row, int step) {
    if (!row) return step>2 || !a->branches->len ? 3:2;
    Branch b=branch(a,row-1);
    return step+(b.expanded && count(get(b.job,"activity")) ? 1:0);
}

static void swarm(App *a, int x, int w) {
    bool focus=a->focus==SWARM;
    fill(0,x,LINES-1,w,SIDE);
    Json *turn=focused_turn(a);
    if (turn)
        label(1,x+2,w-4,(focus?GOLD:TEXT)|A_BOLD,SIDE,"Swarm #%d  ·  %u   ^G",num(turn,"id"),a->jobs->len);
    else
        put(1,x+2,w-4,(focus?GOLD:TEXT)|A_BOLD,SIDE,"Swarm   ^G");
    hit(a,0,x,3,w,7,0);
    rule(3,x,w,focus?GOLD:DIM,SIDE);
    int end=roster(a,x,w), y=5, step=end-y>=15?4:end-y>=11?3:2;
    int cursor=a->swarm_row, last=a->branches->len;
    if (cursor<=last) {
        a->tree_scroll=MIN(a->tree_scroll,cursor);
        int used=0;
        for (int i=cursor; i>=a->tree_scroll; --i) {
            used+=node_height(a,i,step);
            if (used>end-y) { a->tree_scroll=MIN(i+1,cursor); break; }
        }
        if (end-y>=3+last*(step+1)) a->tree_scroll=0;
    }
    a->tree_scroll=MIN(a->tree_scroll,last);
    for (int i=a->tree_scroll; i<=last && y+1<end; ++i) {
        int h=node_height(a,i,step), bg=focus && i==cursor?SELECTED:SIDE;
        fill(y,x+1,MIN(h,end-y),w-2,bg);
        if (!i) {
            bool running=turn && !num(turn,"ended");
            const char *lkey=running || (turn && num(current(a),"active")) ? str(turn,"lead") : lead(a);
            Json *mnode=(turn && eq(str(turn,"lead"),lkey))?turn:NULL;
            const char *m=node_model(a,mnode,lkey);
            put(y,x+2,1,GOLD,bg,"◆");
            put(y,x+4,running ? MAX(1,w-20) : w-5,TEXT|A_BOLD,bg,name(a,lkey));
            if (running) {
                g_autofree char *summary=status(turn);
                put(y,x+w-16,15,GOLD,bg,summary);
            }
            if (*m) {
                const char *role=((int)strlen(m)+15<=w-5)?"Orchestrator":"Orch";
                label(y+1,x+4,w-5,DIM,bg,"%s · %s",role,m);
            } else {
                put(y+1,x+4,w-5,DIM,bg,"Orchestrator");
            }
            if (running) {
                const char *activity=recent_activity(turn);
                if (h>2 && y+2<end) {
                    if (*str(turn,"question")) label(y+2,x+4,w-5,GOLD,bg,"/answer #%d text",num(turn,"id"));
                    else if (activity) put(y+2,x+4,w-5,DIM,bg,activity);
                    else if (!last) put(y+2,x+4,w-5,DIM,bg,"Waiting for tasks");
                }
            } else if (!last && y+2<end) {
                put(y+2,x+4,w-5,DIM,bg,"No tasks yet · ^R Workers");
            }
            hit(a,y,x,MIN(h,end-y),w,HIT_JOB,-1);
        } else {
            Branch b=branch(a,i-1);
            Json *job=b.job, *activity=get(job,"activity");
            const char *key=str(job,"provider");
            const char *m=node_model(a,job,key);
            bool is_lead=eq(str(job,"role"),"lead");
            int left=x+2+b.depth*2, width=w-3-b.depth*2;
            put(y,left,3,DIM,bg,b.expanded?"└─▾":"└─▸");
            g_autofree char *tag=g_strdup_printf("@%s",key);
            int tlen=(int)strlen(tag);
            put(y,left+4,MIN(tlen,width-4),tint(key)|A_BOLD,bg,tag);
            if (*m && width-4>tlen+3)
                label(y,left+4+tlen,width-4-tlen,DIM,bg," · %s",m);
            else if (is_lead && width-4>tlen+2)
                put(y,left+4+tlen,width-4-tlen,GOLD,bg,"  Lead");
            if (is_lead && *m) {
                put(y+1,left+3,7,GOLD,bg,"Lead · ");
                put(y+1,left+10,MAX(1,width-10),step==2?status_color(job):TEXT,bg,str(job,"title"));
            } else {
                put(y+1,left+3,width-3,step==2?status_color(job):TEXT,bg,str(job,"title"));
            }
            int next=y+2;
            if (step>=3 && next<end) {
                g_autofree char *summary=status(job);
                put(next++,left+3,width-3,status_color(job),bg,summary);
            }
            if (b.expanded && count(activity) && next<end)
                put(next,left+3,width-3,DIM,bg,json_object_get_string(at(activity,count(activity)-1)));
            hit(a,y,x,MIN(h,end-y),w,HIT_JOB,b.index);
            hit(a,y,left,1,3,HIT_FOLD,i-1);
        }
        y+=h;
    }
}

static const char *help =
    "Tab / Shift+Tab    Cycle panels\n"
    "Esc                Return to chat or dismiss\n"
    "Enter / Ctrl+J     Send/queue or insert a line\n"
    "/help              All chat commands\n"
    "Ctrl+K / Tab       Command palette / slash completion\n"
    "/also task         Start independent work now\n"
    "/focus #id         Select a run for swarm controls\n"
    "/steer #id text    Redirect an active run\n"
    "/answer #id text   Answer a clarification\n"
    "/goal task         Autonomous goal until verified\n"
    "/permissions mode  ask, workspace, or auto tools\n"
    "/diff or /nvim     Inspect project changes\n"
    "/suspend [provider]  Suspend TUI for interactive CLI\n"
    "↑ ↓ (in chat)      Move across multi-line drafts\n"
    "Ctrl+C / Ctrl+V    Copy or paste the active field\n"
    "Ctrl+N / Ctrl+O    Open, create or switch project\n"
    "Type / ↑ ↓         Filter and select a project\n"
    "Tab                Browse subfolders in Open\n"
    "d                  Remove a project in Projects\n"
    "Ctrl+T             To-dos & queue chord (t/a/g/h/q)\n"
    "F6                 Toggle project to-do drawer\n"
    "F7                 Inspect project Git diff\n"
    "Space / e / d / a  Toggle, edit, delete or Today helper\n"
    "Queue dialog       d Delete, c Clear, Enter Run next\n"
    "Ctrl+P / Ctrl+R    Pick lead or workers\n"
    "Ctrl+G             Inspect the focused swarm\n"
    "j k / ↑ ↓          Move in sidebars and drawers\n"
    "h l / ← →          Collapse or expand\n"
    "Space / + −        Toggle or adjust worker slots\n"
    "PgUp / PgDn        Scroll history or activity\n"
    "F2 / F3 / Ctrl+B   Toggle projects, swarm or both\n"
    "F4 / F5            Settings or refresh quota";

static char *option(App *a, int i) {
    Json *p=provider(a,i);
    if (a->dialog==DELETE_GLOBAL_TODO || a->dialog==DELETE_PROJECT_TODO) return g_strdup(i?"Delete":"Keep");
    if (a->dialog==REMOVE_PROJECT) return g_strdup(i?"Remove":"Keep");
    if (a->dialog==CREATE_PROJECT) {
        const char *choices[]={"Create & initialize Git","Create folder only","Cancel"};
        return g_strdup(choices[CLAMP(i,0,2)]);
    }
    if (a->dialog==QUEUE) {
        const char *msg = json_object_get_string(at(queue_items(a),i));
        g_autofree char *clean = single_line(msg ? msg : "");
        return g_strdup_printf("%d. %s", i+1, clean);
    }
    if (a->dialog==LEAD) {
        const char *m = str(p,"model");
        g_autofree char *id = *m ? g_strdup_printf("@%s · %s",str(p,"key"),m)
                                 : g_strdup_printf("@%s",str(p,"key"));
        return g_strdup_printf("%s %s   %s%s",eq(str(p,"key"),str(a->state,"lead"))?"◆":" ",
               str(p,"label"),id,num(p,"installed")?"":"   unavailable");
    }
    if (a->dialog==ALLOW_KEY) {
        int active = allow_key_index(str(a->state,"allow_key"));
        return g_strdup_printf("%s %s", i==active ? "◆" : " ", allow_key_notes[i]);
    }
    if (a->dialog==SETTINGS) {
        if (!i) return g_strdup_printf("Quota handoffs       %s  ›",str(a->state,"policy"));
        if (i==1) return g_strdup_printf("Show XP              %s",num(a->state,"xp")?"on":"off");
        if (i==4) return g_strdup_printf("Isolate workers      %s",
                                          num(a->state,"isolate")?"on · Git worktrees":"off");
        if (i==5) return g_strdup_printf("Agent sessions        %s",
                                          str(a->state,"sessions"));
        if (i==6) return g_strdup_printf("Peer review          %s",num(a->state,"review")?"on":"off");
        if (i==7) return g_strdup("Project diff         F7");
        if (i==8) return g_strdup_printf("Tool permissions     %s",str(a->state,"permissions"));
        if (i==9) return g_strdup_printf("Allow key            %s  ›",
                                          allow_key_labels[allow_key_index(str(a->state,"allow_key"))]);
        return g_strdup(i==2?"Brief replies        Read preset  ›":"Refresh usage        F5");
    }
    const char *modes[]={"Ask before switching","Off","Automatic · best available"};
    p=provider(a,i-3);
    g_autofree char *target=g_strconcat("to:",str(p,"key"),NULL);
    bool active=eq(str(a->state,"policy"),i<3?policies[i]:target);
    if (i<3) return g_strdup_printf("%s %s",active?"◆":" ",modes[i]);
    return g_strdup_printf("%s Automatic → %s%s",active?"◆":" ",str(p,"label"),
                           num(p,"slots")?"":"   enable in roster first");
}

static void worktree_paths(Json *node, GArray *lines, int width) {
    if (*str(node,"worktree")) {
        append(lines,BLUE,0,-1,g_strdup_printf("Worktree · %s",str(node,"title")));
        wrap(lines,width,TEXT,0,str(node,"worktree"));
    }
    Json *children=get(node,"children");
    for (int i=0; i<count(children); ++i) worktree_paths(at(children,i),lines,width);
}

static void details(App *a, GArray *lines, int width) {
    Json *job=detail_job(a), *turn=at(turns(a),a->turn), *o=job?job:turn;
    const char *key=str(o,job?"provider":"lead");
    const char *m=node_model(a,o,key);
    g_autofree char *summary=status(o);
    if (*m)
        append(lines,tint(key)|A_BOLD,0,-1,g_strdup_printf("@%s · %s  ·  %s",key,m,job?str(job,"title"):"Orchestrator"));
    else
        append(lines,tint(key)|A_BOLD,0,-1,g_strdup_printf("@%s  ·  %s",key,job?str(job,"title"):"Orchestrator"));
    append(lines,status_color(o),0,-1,g_strdup(summary));
    if (job) worktree_paths(job,lines,width);
    else {
        Json *jobs=get(turn,"jobs");
        for (int i=0; i<count(jobs); ++i) worktree_paths(at(jobs,i),lines,width);
    }
    if (*str(o,"handoff_from"))
        append(lines,GOLD,0,-1,g_strdup_printf("Handoff from @%s",str(o,"handoff_from")));
    wrap(lines,width,TEXT,0,str(o,job?"task":"request"));
    if (!job) exchanges(turn,lines,width);
    Json *activity=get(o,"activity");
    for (int i=0; i<count(activity); ++i) wrap(lines,width,DIM,0,json_object_get_string(at(activity,i)));
    if (*str(o,job?"result":"reply")) {
        append(lines,GREEN|A_BOLD,0,-1,g_strdup("Report"));
        wrap(lines,width,TEXT,0,str(o,job?"result":"reply"));
    }
    Json *messages=get(o,"messages");
    for (int i=0; i<count(messages); ++i) {
        wrap(lines,width,BLUE,0,str(at(messages,i),"question"));
        wrap(lines,width,TEXT,0,str(at(messages,i),"answer"));
    }
}

static void draw_picker(App *a, int y, int left, int h, int width) {
    bool opening=a->dialog==OPEN, pal=a->dialog==PALETTE;
    fill(y+2,left-1,1,width+2,FIELD);
    editor(&a->field,y+2,left,1,width,true,
           pal?"Filter slash commands…":opening?"Search, enter path, or type a new project name":"Filter open projects");
    int n=options(a), area=h-7, first=MAX(0,a->choice-area+1);
    for (int i=first; i<n && i-first<area; ++i) {
        int row=y+4+i-first, bg=i==a->choice?SELECTED:SIDE;
        fill(row,left-1,1,width+2,bg);
        hit(a,row,left-1,1,width+2,HIT_ROW,i);
        if (pal) {
            Json *item=at(a->commands,palette_index(a,i));
            const char *usage=str(item,"usage"), *summary=str(item,"summary");
            int uw=MIN(24, width/2);
            put(row,left,uw,(num(item,"arg")?BLUE:GOLD)|A_BOLD,bg,usage);
            if (width > uw + 2) put(row,left+uw+2,width-uw-2,DIM,bg,summary);
            continue;
        }
        if (!opening && i==n-1) {
            put(row,left,width,GOLD,bg,"+ Open project");
            continue;
        }
        int index=opening ? i : switch_index(a,i);
        Json *item=at(opening ? a->matches : get(a->state,"projects"),index);
        bool create=opening && num(item,"create");
        bool marked=opening ? num(item,"open") : index==a->selected;
        if (create) {
            put(row,left,1,GREEN|A_BOLD,bg,"+");
            put(row,left+2,3,GREEN,bg,"new");
        } else {
            if (marked) put(row,left,1,GOLD,bg,"◆");
            if (num(item,"git")) put(row,left+2,3,GREEN,bg,"git");
        }
        int offset=opening ? 6 : 2;
        int name_width=MIN((int)g_utf8_strlen(str(item,"name"),-1), (width-offset)/2);
        put(row,left+offset,name_width,TEXT|A_BOLD,bg,str(item,"name"));
        offset+=name_width+2;
        if (offset < width) {
            const char *path=str(item,"display");
            if (!*path) path=str(item,"path");
            int length=g_utf8_strlen(path,-1);
            if (length>width-offset) {
                put(row,left+offset++,1,DIM,bg,"…");
                path=g_utf8_offset_to_pointer(path,length-(width-offset));
            }
            put(row,left+offset,width-offset,DIM,bg,path);
        }
    }
    if (!n) put(y+4,left,width,DIM,SIDE,pal?"No matching commands":a->matches?"No matches":"Searching…");
    if (a->picker_error) put(y+h-3,left,width,RED,SIDE,a->picker_error);
    put(y+h-2,left,width,DIM,SIDE,pal?"↑ ↓ Move   Enter Run or fill   Esc Back":
                                  opening?"↑ ↓ Move   Tab Browse   Enter Open / Create   Esc Back":
                                          "↑ ↓ Move   Enter Choose   Esc Back");
}

static void draw_dialog(App *a, Json *request) {
    const char *titles[]={"","Open project","Switch project","Choose orchestrator","Settings",
                          "Quota handoffs","Swarm activity","Keyboard shortcuts","Brief replies",
                          "Add Today item","Edit Today item","Delete Today item?",
                          "Add project to-do","Edit project to-do","Delete project to-do?",
                          "Remove project?","Queued messages","","Commands","Allow key",
                          "Create project?"};
    bool picker=!request && (a->dialog==OPEN || a->dialog==SWITCH || a->dialog==PALETTE);
    bool panel=!request && a->dialog==PANEL;
    int w=MIN(COLS-4,panel?110:request || picker || a->dialog==DETAILS || a->dialog==SKILL || a->dialog==QUEUE?78:60);
    int n=request?0:options(a);
    bool ask=a->dialog==DETAILS && eq(str(detail_job(a),"role"),"lead");
    bool todo=a->dialog==ADD_GLOBAL_TODO || a->dialog==EDIT_GLOBAL_TODO ||
              a->dialog==ADD_PROJECT_TODO || a->dialog==EDIT_PROJECT_TODO;
    bool field=!request && (ask || todo);
    int h=MIN(LINES-2,panel?36:picker?21:a->dialog==QUEUE?MAX(9,MIN(18,n+6)):n?n+6:!request && todo?9:23);
    int x=(COLS-w)/2, y=(LINES-h)/2, left=x+3, width=w-6;
    g_array_set_size(a->hits,0);
    cursor_y=-1;
    fill(y,x,h,w,SIDE);
    rule(y,x,w,GOLD,SIDE);
    rule(y+h-1,x,w,DIM,SIDE);
    const char *heading=panel ? str(a->panel,"title")
                      : request ? (eq(str(request,"kind"),"suspend") ? "Interactive permission fallback" : "Permission required")
                      : titles[a->dialog];
    put(y+1,left,width,GOLD|A_BOLD,SIDE,*heading ? heading : "Git diff");
    if (picker) { draw_picker(a,y,left,h,width); return; }
    const char *hint="PgUp / PgDn  Scroll     Esc  Close";
    g_autofree char *perm_hint=NULL;
    int area=h-5-(field?3:0);
    if (a->dialog==QUEUE && !request) {
        bool busy=num(current(a),"active");
        if (!n) {
            put(y+3,left,width,DIM,SIDE,"No queued messages.");
            hint="Esc  Close";
        } else {
            put(y+2,left,width,DIM,SIDE,busy?"Auto-runs when the current turn finishes":
                                             "Idle · Enter runs the next queued message");
            int first=MAX(0,a->choice-area+1);
            for (int i=first; i<n && i-first<area; ++i) {
                g_autofree char *s=option(a,i);
                int bg=i==a->choice?SELECTED:SIDE, row=y+3+i-first;
                fill(row,left-1,1,width+2,bg);
                put(row,left,width,i==a->choice?GOLD|A_BOLD:TEXT,bg,s);
                hit(a,row,left-1,1,width+2,HIT_ROW,i);
            }
            hint=busy?"↑ ↓ Move   d Delete   c Clear   Esc Close":
                      "↑ ↓ Move   Enter Run next   d Delete   c Clear   Esc Close";
        }
    } else if (n) {
        if (a->dialog==DELETE_GLOBAL_TODO)
            put(y+2,left,width,TEXT,SIDE,str(at(global_todos(a),a->project_row),"text"));
        if (a->dialog==DELETE_PROJECT_TODO)
            put(y+2,left,width,TEXT,SIDE,str(at(todos(a),a->project_todo_row),"text"));
        if (a->dialog==REMOVE_PROJECT) {
            Json *project=at(get(a->state,"projects"),a->project_row-count(global_todos(a)));
            label(y+2,left,width,TEXT,SIDE,"%s · Delete saved chat and to-dos",str(project,"name"));
        }
        if (a->dialog==CREATE_PROJECT) {
            const char *disp=a->create_display && *a->create_display ? a->create_display : (a->create_path ? a->create_path : "");
            label(y+2,left,width,TEXT,SIDE,"%s",disp);
        }
        int first=MAX(0,a->choice-area+1);
        for (int i=first; i<n && i-first<area; ++i) {
            g_autofree char *s=option(a,i);
            int bg=i==a->choice?SELECTED:SIDE, row=y+3+i-first;
            fill(row,left-1,1,width+2,bg);
            put(row,left,width,i==a->choice?GOLD|A_BOLD:TEXT,bg,s);
            hit(a,row,left-1,1,width+2,HIT_ROW,i);
        }
        hint="↑ ↓  Move     Enter  Choose     Esc  Back";
        if (a->dialog==SETTINGS && a->choice==4)
            hint="Clean Git worktrees · edits stay there for review";
        if (a->dialog==SETTINGS && a->choice==5)
            hint="Auto · Off · Disk also saves Codex transcripts";
        if (a->dialog==SETTINGS && a->choice==6)
            hint="Independent cross-provider review after runs finish";
        if (a->dialog==SETTINGS && a->choice==7)
            hint="Inspect staged, unstaged and untracked Git changes";
        if (a->dialog==SETTINGS && a->choice==8)
            hint="ask · workspace (safe local) · auto (unattended)";
        if (a->dialog==SETTINGS && a->choice==9)
            hint="Key to allow permission prompts · or /allowkey";
    } else {
        g_autoptr(GArray) lines=lines_new();
        if (request) {
            wrap(lines,width,DIM,0,str(request,"path"));
            wrap(lines,width,TEXT,0,str(request,"prompt"));
            const char *ak=allow_key_hints[allow_key_index(str(a->state,"allow_key"))];
            const char *kind=str(request,"kind");
            bool suspend_req=eq(kind,"suspend");
            bool tool=eq(kind,"tool");
            if (suspend_req) {
                g_autofree char *b1=g_strdup_printf("%s/^S  Suspend TUI",ak);
                const char *b2="Esc  Decline";
                int w1=(int)strlen(b1), w2=(int)strlen(b2);
                if (w1+5+w2+5+10<=width)
                    perm_hint=g_strdup_printf("%s     %s     PgDn  More",b1,b2);
                else
                    perm_hint=g_strdup_printf("%s     %s",b1,b2);
                hit(a,y+h-2,left,1,w1,HIT_SUSPEND,0);
                hit(a,y+h-2,left+w1+5,1,w2,HIT_DECLINE,0);
            } else if (tool && num(request,"can_suspend")) {
                g_autofree char *b1=g_strdup_printf("%s  Allow once",ak);
                const char *b2="^A  Allow session", *b3="^S  Suspend", *b4="Esc  Decline";
                int w1=(int)strlen(b1), w2=(int)strlen(b2), w3=(int)strlen(b3), w4=(int)strlen(b4);
                int gap=(w1+w2+w3+w4+3*4<=width)?4:3;
                const char *sep=gap==4?"    ":"   ";
                if (w1+w2+w3+w4+4*gap+10<=width)
                    perm_hint=g_strdup_printf("%s%s%s%s%s%s%s%sPgDn  More",b1,sep,b2,sep,b3,sep,b4,sep);
                else
                    perm_hint=g_strdup_printf("%s%s%s%s%s%s%s",b1,sep,b2,sep,b3,sep,b4);
                hit(a,y+h-2,left,1,w1,HIT_ALLOW,0);
                hit(a,y+h-2,left+w1+gap,1,w2,HIT_ALLOW_SESSION,0);
                hit(a,y+h-2,left+w1+gap+w2+gap,1,w3,HIT_SUSPEND,0);
                hit(a,y+h-2,left+w1+gap+w2+gap+w3+gap,1,w4,HIT_DECLINE,0);
            } else if (tool) {
                g_autofree char *b1=g_strdup_printf("%s  Allow once",ak);
                const char *b2="^A  Allow session", *b3="Esc  Decline";
                perm_hint=g_strdup_printf("%s    %s    %s    PgDn  More",b1,b2,b3);
                int w1=(int)strlen(b1), w2=(int)strlen(b2), w3=(int)strlen(b3);
                hit(a,y+h-2,left,1,w1,HIT_ALLOW,0);
                hit(a,y+h-2,left+w1+4,1,w2,HIT_ALLOW_SESSION,0);
                hit(a,y+h-2,left+w1+4+w2+4,1,w3,HIT_DECLINE,0);
            } else {
                g_autofree char *b1=g_strdup_printf("%s  Allow",ak);
                const char *b2="Esc  Decline";
                perm_hint=g_strdup_printf("%s     %s     PgDn  More",b1,b2);
                int w1=(int)strlen(b1), w2=(int)strlen(b2);
                hit(a,y+h-2,left,1,w1,HIT_ALLOW,0);
                hit(a,y+h-2,left+w1+5,1,w2,HIT_DECLINE,0);
            }
            hint=perm_hint;
        } else if (panel) {
            if (eq(str(a->panel,"kind"),"diff")) {
                g_auto(GStrv) raw=g_strsplit(str(a->panel,"text"),"\n",-1);
                for (int r=0; raw && raw[r]; ++r) {
                    const char *ln=raw[r];
                    int st=TEXT;
                    if (g_str_has_prefix(ln,"diff --git ") || g_str_has_prefix(ln,"Untracked files:") ||
                        g_str_has_prefix(ln,"===")) st=GOLD|A_BOLD;
                    else if (g_str_has_prefix(ln,"+++ ") || g_str_has_prefix(ln,"--- ") ||
                             g_str_has_prefix(ln,"index ")) st=TEXT|A_BOLD;
                    else if (g_str_has_prefix(ln,"@@")) st=BLUE|A_BOLD;
                    else if (ln[0]=='+') st=GREEN;
                    else if (ln[0]=='-') st=RED;
                    else if (ln[0]=='[' && strstr(ln,"truncated")) st=DIM;
                    wrap(lines,width,st,0,ln);
                }
            } else {
                wrap(lines,width,TEXT,0,str(a->panel,"text"));
            }
            hint="j/k or PgUp/PgDn  Scroll    Esc  Close";
        } else if (a->dialog==DETAILS) {
            details(a,lines,width);
            hint="Tab  Next agent    PgUp / PgDn  Scroll    Esc  Close";
        } else if (todo) {
            bool global=a->dialog==ADD_GLOBAL_TODO || a->dialog==EDIT_GLOBAL_TODO;
            put(y+3,left,width,DIM,SIDE,global?"Global · shared across projects":str(current(a),"name"));
            hint="Enter  Save     Esc  Cancel";
        } else if (a->dialog==HELP) {
            const char *ak=allow_key_labels[allow_key_index(str(a->state,"allow_key"))];
            g_autofree char *pair=g_strdup_printf("%s / ^A / Esc",ak);
            g_autofree char *allow_line=g_strdup_printf("%-18s Allow once, session, or decline (F4 Allow key)",pair);
            wrap(lines,width,TEXT,0,help);
            wrap(lines,width,TEXT,0,allow_line);
            wrap(lines,width,TEXT,0,"Ctrl+X / Ctrl+Q    Cancel run or quit");
        } else wrap(lines,width,TEXT,0,a->skill);
        display_lines(a,lines,y+3,left,area,width,SIDE,request?&a->permission_scroll:&a->detail_scroll,false);
    }
    if (field) {
        fill(y+h-5,left-1,2,width+2,FIELD);
        bool waiting=ask && num(a->state,"asking");
        editor(&a->field,y+h-5,left,2,width,!waiting,
               waiting?"Waiting for lead…":ask?"Ask this lead…":"What needs doing?");
    }
    put(y+h-2,left,width,request?GOLD:DIM,SIDE,hint);
}

static void footer(App *a) {
    int y=LINES-1;
    fill(y,0,1,COLS,FIELD);
    put(y,1,9,SEND|A_BOLD,FIELD," WRANGLR ");
    int x=12;
    const char *hint=COLS>100?"Tab Focus  F2 Projects  F3 Swarm  F6 To-dos  ^T Menu  ^P Lead  ^R Workers  F4 Settings  F1 Help":
                         COLS>=72?"Tab Focus  ^T Menu  ^P Lead  ^R Workers  F4 Settings  F1 Help":"Tab Focus  F1 Help";
    if (a->focus==CHAT && num(current(a),"active"))
        hint="Tab Focus  /also  /steer  /focus  /help  ^X Stop";
    if (a->focus==PROJECTS) hint=a->project_row<count(global_todos(a)) ?
        "Space Toggle   a Helper   e Edit   d Delete   + Add   ^T Menu   Esc Chat":
        "↑ ↓ Move   Enter Open   d Remove   ^O Projects   ^T Menu   Esc Chat";
    if (a->focus==PROJECT_TODOS) hint="Space Toggle   a/+ Add   e Edit   d Delete   F6 Hide   Esc Chat";
    if (a->focus==SWARM) hint=a->swarm_row>(int)a->branches->len ?
        "Space Toggle    + − Slots    F5 Refresh    Esc Chat":"↑ ↓ Move    Space Expand    Enter Inspect    Esc Chat";
    bool message=g_get_monotonic_time()<a->until;
    if (a->ctrl_t_chord)
        put(y,x,COLS-x-9,GOLD,FIELD,"^T: t Project to-dos · a Add project · g Add Today · h Helper · q Queue · Esc Cancel");
    else
        put(y,x,COLS-x-9,message?GOLD:TEXT,FIELD,message?a->notice:hint);
    put(y,COLS-8,8,TEXT,FIELD,"^Q Quit");
    hit(a,y,COLS-8,1,8,17,0);
}

void draw(App *a) {
    cursor_y=-1;
    g_array_set_size(a->hits,0);
    bkgdset(' '|COLOR_PAIR(TEXT));
    erase();
    if (COLS<38 || LINES<17)
        put(0,0,COLS,GOLD,BASE,"Wranglr · resize to 38×17  ^Q Quit");
    else if (!a->state)
        put(1,2,COLS-3,GOLD,BASE,"◥◣  Wranglr   ·   Finding providers…");
    else {
        int l=showing(a,PROJECTS)?24:0;
        int r=showing(a,SWARM)?(COLS>=114?34:31):0;
        bool center=COLS-l-r>=38;
        if (!center) { if (l) l=COLS; else r=COLS; }
        if (l) projects(a,l);
        if (center) conversation(a,l,COLS-l-r);
        if (r) swarm(a,COLS-r,r);
        footer(a);
        Json *request=g_queue_peek_head(a->permissions);
        if (a->dialog || request) draw_dialog(a,request);
    }
    curs_set(cursor_y>=0);
    if (cursor_y>=0) move(cursor_y,cursor_x);
    refresh();
}
