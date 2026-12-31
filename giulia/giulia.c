/* Fa parlare la voce Ivona "Giulia" con il suo motore per Android (libttsivona.so), senza Android: il motore è una libreria per
 * programmi Java, qui le funzioni di Java che chiama sono finte. Gira con qemu-arm; lo avvia echobridge/giulia.py, lo compila build.sh.
 *   giulia <cartella dati> <velocità, 100 = normale>
 * Da stdin una frase per riga (UTF-8; una riga vuota interrompe quella in corso). Su stdout blocchi "lunghezza (int32), PCM 16 bit
 * mono 22050 Hz": lunghezza 0 = frase finita, negativa = errore. Il primo blocco è uno 0: pronta. */
typedef unsigned size_t;
typedef struct { int fd; short events, revents; } pollfd;
int printf(const char *, ...); int fprintf(void *, const char *, ...); int vsnprintf(char *, size_t, const char *, __builtin_va_list);
void *dlopen(const char *, int); void *dlsym(void *, const char *); char *dlerror(void);
int read(int, void *, size_t), write(int, const void *, size_t), dup(int), dup2(int, int), poll(pollfd *, unsigned, int);
void _exit(int) __attribute__((noreturn)); void *malloc(size_t); void free(void *); void *memcpy(void *, const void *, size_t); int strcmp(const char *, const char *);
int main(int, char **, char **); void __libc_init(void *, void *, void *, void *);

/* avvio senza i file di Android per compilare: quello che fa crtbegin.o */
static void (*none[1])(void) = {0};
static struct { void *pre, *init, *fini; } arrays = {none, none, none};
__attribute__((used)) void begin(void *sp) { __libc_init(sp, 0, (void *)main, &arrays); }
__asm__(".arm\n.globl _start\n_start: mov r0, sp\n bic sp, sp, #7\n bl begin\n");

static int out;
static void put(const void *p, int n) {
    for (int k; n > 0; p = (const char *)p + k, n -= k) if ((k = write(out, p, n)) <= 0) _exit(0);
}
static void block(int n, const void *p) { put(&n, 4); if (n > 0) put(p, n); }
static void die(const char *what, const char *why) {
    char b[600]; const char *s[] = {what, ": ", why, "\n"}; int n = 0;
    for (int i = 0; i < 4; i++) for (const char *c = s[i] ? s[i] : "?"; *c && n < 599; c++) b[n++] = *c;
    write(2, b, n); _exit(1);
}

/* La libc di Android a 32 bit si blocca se il numero del processo supera 65535, come capita in un container acceso da tempo:
 * qui ogni thread ne usa uno piccolo. Il numero è il terzo campo della sua struttura, puntata dal secondo posto del TLS.
 * Per il primo thread va fatto prima che si avvii la libc stessa: da .preinit_array. */
static void small_tid(void) {
    static int last; void **tls;
    __asm__("mrc p15, 0, %0, c13, c0, 3" : "=r"(tls));
    ((int *)tls[1])[2] = __sync_add_and_fetch(&last, 1);
}
__attribute__((section(".preinit_array"), used)) static void (*early)(void) = small_tid;
typedef struct { void *(*run)(void *); void *arg; } Start;
static void *thread(void *p) { Start s = *(Start *)p; free(p); small_tid(); return s.run(s.arg); }
int pthread_create(void *t, const void *attr, void *(*run)(void *), void *arg) {   /* al posto di quella della libc */
    static int (*real)(void *, const void *, void *(*)(void *), void *);
    if (!real) real = dlsym(dlopen("libc.so", 2), "pthread_create");
    Start *s = malloc(sizeof *s); s->run = run; s->arg = arg;
    int r = real(t, attr, thread, s);
    if (r) free(s);
    return r;
}

/* i messaggi del motore: solo avvisi ed errori */
int __android_log_vprint(int level, const char *tag, const char *f, __builtin_va_list a) {
    char b[400]; int n;
    if (level < 5) return 0;
    n = vsnprintf(b, sizeof b - 1, f, a); if (n > (int)sizeof b - 2) n = sizeof b - 2;
    b[n++] = '\n'; return write(2, b, n);
}
int __android_log_print(int level, const char *tag, const char *f, ...) {
    __builtin_va_list a; __builtin_va_start(a, f); int r = __android_log_vprint(level, tag, f, a); __builtin_va_end(a); return r;
}

/* la "macchina Java": le stringhe sono char *, gli oggetti un indirizzo qualsiasi. Il numero è la posizione nella tabella di JNI */
#define OBJ ((void *)&out)
static signed char pcm[8192];
static int stopped, count;
static int nothing(void) { return 0; }
static void *object(void) { return OBJ; }
static const char *chars(void *e, const char *s, char *copy) { if (copy) *copy = 0; return s; }
static int length(void *e, void *array) { return sizeof pcm; }
static void copy_in(void *e, char *array, int at, int n, const void *p) { memcpy(array + at, p, n); }
static int audio(void *e, void *o, void *method, int *arg) {                       /* audioAvailableClbk(byte pronti, non finito) */
    pollfd p = {0, 1, 0};
    if (stopped) return 0;
    if (arg[0] > 0) { block(arg[0], pcm); count += arg[0]; }
    if (poll(&p, 1, 0) > 0) { stopped = 1; return 0; }                             /* riga vuota, o echobridge non c'è più */
    return arg[1] == 0;
}
static void *env[233], *vm[8], *envp = env, *vmp = vm;
static int get_env(void *v, void **e) { *e = &envp; return 0; }

static char line[16384];
static int next_line(void) {
    for (int n = 0;;) {
        char c;
        if (read(0, &c, 1) <= 0) return 0;
        if (c == '\n') { line[n] = 0; if (n) return 1; continue; }
        if (n < (int)sizeof line - 1) line[n++] = c;
    }
}

int main(int argc, char **argv, char **e) {
    if (argc != 3) die("uso", "giulia <cartella dati> <velocità>");
    out = dup(1); dup2(2, 1);                                                      /* quello che stampa il motore non finisce nell'audio */
    for (int i = 0; i < 233; i++) env[i] = nothing;
    env[6] = env[21] = env[31] = env[33] = env[113] = env[167] = object;           /* FindClass, NewGlobalRef, GetObjectClass, Get(Static)MethodID, NewStringUTF */
    env[50] = audio; env[169] = chars; env[171] = length; env[184] = chars; env[208] = copy_in;
    vm[4] = vm[6] = get_env; vm[5] = nothing;
    void *h = dlopen("libttsivona.so", 2);
    if (!h) die("motore", dlerror());
    ((int (*)(void *, void *))dlsym(h, "JNI_OnLoad"))(&vmp, 0);
#define CALL(name, ...) ({ int (*f)() = dlsym(h, "Java_com_ivona_ttslib_ics_NativeIVONAEngine" name); if (!f) die("manca", name); f(&envp, OBJ, ##__VA_ARGS__); })
    CALL("_setEnvRuntime", argv[1], argv[1]);
    CALL("_create");
    if (CALL("_onLoadLanguage", "ita", "ITA", "giulia") < 0 || CALL("_getSampleRate") != 22050) die("voce", "non caricata");
    if (strcmp(argv[2], "100")) CALL("ICS_setProperty", "rate", argv[2]);
    block(0, 0);
    while (next_line()) {
        stopped = count = 0;
        int r = CALL("ICS_synthesizeText__Ljava_lang_String_2_3B", line, pcm);
        block(stopped || (r >= 0 && count) ? 0 : -1, 0);
    }
    _exit(0);
}
