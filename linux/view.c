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

static void wrap(GArray *lines, int width, int fg, int indent, const char *s) {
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
        append(lines,fg,indent,-1,g_strndup(s,p-s));
        s=(*p=='\n' || *p==' ') ? p+1 : p;
    } while (*s);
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
    Json *list=get(a->state,"projects"), *items=todos(a);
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
    put(5,2,6,focus?GOLD:DIM,SIDE,"TO-DO");
    if (n) label(5,9,w-16,done==n?GREEN:DIM,SIDE,"%d/%d",done,n);
    put(5,w-7,5,DIM,SIDE,"+  ^T");
    hit(a,5,0,1,w,20,0);
    if (!n && !scroll) {
        put(top,2,w-4,DIM,SIDE,"+ Add a to-do");
        hit(a,top,0,1,w,20,0);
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
        hit(a,y,0,1,w,HIT_TODO,i);
        hit(a,y,w-3,1,3,HIT_EDIT,i);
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

static const char *recent_activity(App *a, Json *turn) {
    if (eq(str(turn,"status"),"working")) {
        const char *recent=NULL;
        for (guint i=0; i<a->jobs->len; ++i) {
            Json *job=g_ptr_array_index(a->jobs,i), *events=get(job,"activity");
            if (num(job,"ended") || !count(events)) continue;
            const char *last=json_object_get_string(at(events,count(events)-1));
            if (!recent || strcmp(last,recent)>0) recent=last;
        }
        return recent;
    }
    Json *events=get(turn,"activity");
    return count(events)?json_object_get_string(at(events,count(events)-1)):NULL;
}

static void conversation(App *a, int x, int w) {
    Json *t=latest(a);
    int pad=w>=56?3:2, width=w-2*pad, left=x+pad;
    int top=4, box=LINES-7, h=box-top-1;
    label(1,left,width-(t?16:0),TEXT|A_BOLD,BASE,"%s  ▾",str(current(a),"name"));
    if (t) {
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
        if (h>3) put(y+3,left,width,DIM,BASE,"^P  Pick a lead     ^R  Choose workers");
    } else {
        g_autoptr(GArray) lines=lines_new();
        int xp=0;
        for (int i=0; i<count(turns(a)); ++i) {
            Json *turn=at(turns(a),i);
            time_t stamp=num(turn,"started");
            char when[16];
            strftime(when,sizeof when,"%H:%M",localtime(&stamp));
            if (i) append(lines,DIM,0,-1,g_strdup(""));
            append(lines,BLUE|A_BOLD,0,-1,g_strdup_printf("You   %s",when));
            wrap(lines,width,TEXT,2,str(turn,"request"));
            append(lines,DIM,0,-1,g_strdup(""));
            append(lines,GOLD|A_BOLD,0,-1,g_strdup_printf("◆ %s   ·  Orchestrator",name(a,str(turn,"lead"))));
            if (*str(turn,"reply"))
                wrap(lines,width,eq(str(turn,"status"),"failed")?RED:TEXT,2,str(turn,"reply"));
            if (!num(turn,"ended")) {
                const char *activity=recent_activity(a,turn);
                if (activity) wrap(lines,width,DIM,2,activity);
            }
            int jobs=task_count(turn);
            if (jobs && eq(str(turn,"status"),"done")) xp+=10;
            if (jobs || !num(turn,"ended") || *str(turn,"handoff_from")) {
                g_autofree char *summary=status(turn);
                append(lines,status_color(turn),2,i,g_strdup_printf("%s   %d task%s  ›",
                       summary,jobs,jobs==1?"":"s"));
            }
        }
        if (num(a->state,"xp"))
            label(2,x+w-pad-17,17,LILAC,BASE,"   Lv %d  ·  %d XP",xp/50+1,xp);
        display_lines(a,lines,top,left,h,width,BASE,&a->chat_scroll,true);
        if (a->chat_scroll) put(box-1,left,width,GOLD,BASE,"↓  PgDn to latest");
    }
    bool focus=a->focus==CHAT, busy=num(current(a),"active");
    fill(box,x+1,5,w-2,FIELD);
    rule(box,x+1,w-2,focus?GOLD:DIM,FIELD);
    rule(box+4,x+1,w-2,focus?GOLD:DIM,FIELD);
    editor(draft(a),box+1,left,2,width,focus,"Message the orchestrator…");
    label(box+3,left,width-9,tint(lead(a)),FIELD,"◆ %s ▾%s",name(a,lead(a)),width>36?"   ·  Brief replies":"");
    put(box+3,x+w-pad-8,8,(busy?BAR:SEND)|A_BOLD,FIELD,busy?" Stop ^X":" Send ↵ ");
    hit(a,box+3,left,1,width-9,16,0);
    hit(a,box+3,x+w-pad-8,1,8,busy?24:HIT_CHAT,1);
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
    if (!row) return step>2?3:2;
    Branch b=branch(a,row-1);
    return step+(b.expanded && count(get(b.job,"activity")) ? 1:0);
}

static void swarm(App *a, int x, int w) {
    bool focus=a->focus==SWARM;
    fill(0,x,LINES-1,w,SIDE);
    label(1,x+2,w-4,(focus?GOLD:TEXT)|A_BOLD,SIDE,"Swarm  %u   ^G",a->jobs->len);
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
            put(y,x+2,1,GOLD,bg,"◆");
            put(y,x+4,w-5,TEXT|A_BOLD,bg,name(a,lead(a)));
            put(y+1,x+4,w-5,DIM,bg,"Orchestrator");
            hit(a,y,x,2,w,HIT_JOB,-1);
        } else {
            Branch b=branch(a,i-1);
            Json *job=b.job, *activity=get(job,"activity");
            const char *key=str(job,"provider");
            int left=x+2+b.depth*3, width=w-3-b.depth*3;
            put(y,left,3,DIM,bg,b.expanded?"└─▾":"└─▸");
            label(y,left+4,width-4,tint(key)|A_BOLD,bg,"@%s%s",key,
                  eq(str(job,"role"),"lead")?"  Lead":"");
            put(y+1,left+3,width-3,step==2?status_color(job):TEXT,bg,str(job,"title"));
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
    "Enter / Ctrl+J     Send or insert a line\n"
    "Ctrl+N / Ctrl+O    Open or switch project\n"
    "Ctrl+T             Add a project to-do\n"
    "Space / e / d      Toggle, edit or delete a to-do\n"
    "Ctrl+P / Ctrl+R    Pick lead or workers\n"
    "Ctrl+G             Inspect the latest swarm\n"
    "j k / ↑ ↓          Move in sidebars\n"
    "h l / ← →          Collapse or expand\n"
    "Space / + −        Toggle or adjust worker slots\n"
    "PgUp / PgDn        Scroll history or activity\n"
    "F2 / F3 / Ctrl+B   Toggle projects, swarm or both\n"
    "F4 / F5            Settings or refresh quota\n"
    "Ctrl+Y / Esc       Allow or decline a request\n"
    "Ctrl+X / Ctrl+Q    Cancel run or quit";

static char *option(App *a, int i) {
    Json *p=provider(a,i);
    if (a->dialog==DELETE_TODO) return g_strdup(i?"Delete":"Keep");
    if (a->dialog==SWITCH) {
        Json *project=at(get(a->state,"projects"),i);
        if (!project) return g_strdup("+ Open project");
        return g_strdup_printf("%s %s   %s",i==a->selected?"◆":" ",str(project,"name"),str(project,"path"));
    }
    if (a->dialog==LEAD)
        return g_strdup_printf("%s %s   @%s%s",eq(str(p,"key"),str(a->state,"lead"))?"◆":" ",
               str(p,"label"),str(p,"key"),num(p,"installed")?"":"   unavailable");
    if (a->dialog==SETTINGS) {
        if (!i) return g_strdup_printf("Quota handoffs       %s  ›",str(a->state,"policy"));
        if (i==1) return g_strdup_printf("Show XP              %s",num(a->state,"xp")?"on":"off");
        if (i==4) return g_strdup_printf("Isolate workers      %s",num(a->state,"demo")?"real projects only":
                                          num(a->state,"isolate")?"on · Git worktrees":"off");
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
    g_autofree char *summary=status(o);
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

static void draw_dialog(App *a, Json *request) {
    const char *titles[]={"","Open project","Switch project","Choose orchestrator","Settings",
                          "Quota handoffs","Swarm activity","Keyboard shortcuts","Brief replies",
                          "Add to-do","Edit to-do","Delete to-do?"};
    int w=MIN(COLS-4,request || a->dialog==DETAILS || a->dialog==SKILL?78:60);
    int n=request?0:options(a);
    bool ask=a->dialog==DETAILS && eq(str(detail_job(a),"role"),"lead");
    bool todo=a->dialog==ADD_TODO || a->dialog==EDIT_TODO;
    bool field=!request && (a->dialog==OPEN || ask || todo);
    int h=MIN(LINES-2,n?n+6:!request && (a->dialog==OPEN || todo)?9:23);
    int x=(COLS-w)/2, y=(LINES-h)/2, left=x+3, width=w-6;
    g_array_set_size(a->hits,0);
    cursor_y=-1;
    fill(y,x,h,w,SIDE);
    rule(y,x,w,GOLD,SIDE);
    rule(y+h-1,x,w,DIM,SIDE);
    put(y+1,left,width,GOLD|A_BOLD,SIDE,request?"Permission required":titles[a->dialog]);
    const char *hint="PgUp / PgDn  Scroll     Esc  Close";
    int area=h-5-(field?3:0);
    if (n) {
        if (a->dialog==DELETE_TODO)
            put(y+2,left,width,TEXT,SIDE,str(at(todos(a),a->project_row),"text"));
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
    } else {
        g_autoptr(GArray) lines=lines_new();
        if (request) {
            wrap(lines,width,DIM,0,str(request,"path"));
            wrap(lines,width,TEXT,0,str(request,"prompt"));
            hint="^Y  Allow     Esc  Decline     PgDn  More";
        } else if (a->dialog==DETAILS) {
            details(a,lines,width);
            hint="Tab  Next agent    PgUp / PgDn  Scroll    Esc  Close";
        } else if (todo) {
            put(y+3,left,width,DIM,SIDE,str(current(a),"name"));
            hint="Enter  Save     Esc  Cancel";
        } else if (a->dialog==OPEN) {
            wrap(lines,width,DIM,0,"Directory path");
            hint="Enter  Open     Esc  Back";
        } else wrap(lines,width,TEXT,0,a->dialog==HELP?help:a->skill);
        display_lines(a,lines,y+3,left,area,width,SIDE,request?&a->permission_scroll:&a->detail_scroll,false);
    }
    if (field) {
        fill(y+h-5,left-1,2,width+2,FIELD);
        bool waiting=ask && num(a->state,"asking");
        editor(&a->field,y+h-5,left,2,width,!waiting,
               waiting?"Waiting for lead…":ask?"Ask this lead…":todo?"What needs doing?":"~/Projects/my-app");
    }
    put(y+h-2,left,width,request?GOLD:DIM,SIDE,hint);
}

static void footer(App *a) {
    int y=LINES-1;
    fill(y,0,1,COLS,FIELD);
    bool demo=num(a->state,"demo");
    put(y,1,9,(demo?BAR:SEND)|A_BOLD,FIELD,demo?" DEMO ":" WRANGLR ");
    int x=demo?9:12;
    const char *hint=COLS>100?"Tab Focus   F2 Projects   F3 Swarm   ^P Lead   ^R Workers   F4 Settings   F1 Help":
                         COLS>=72?"Tab Focus  ^P Lead  ^R Workers  F4 Settings  F1 Help":"Tab Focus  F1 Help";
    if (a->focus==PROJECTS) hint=a->project_row<count(todos(a)) ?
        "Space Toggle   e Edit   d Delete   ^T Add   ^O Projects   Esc Chat":
        "↑ ↓ Move   Enter Open   ^T To-do   ^O Projects   Esc Chat";
    if (a->focus==SWARM) hint=a->swarm_row>(int)a->branches->len ?
        "Space Toggle    + − Slots    F5 Refresh    Esc Chat":"↑ ↓ Move    Space Expand    Enter Inspect    Esc Chat";
    bool message=g_get_monotonic_time()<a->until;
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
        int r=showing(a,SWARM)?31:0;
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
