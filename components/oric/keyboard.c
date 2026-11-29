/*
 * The keyboard (docs/oric-hardware.md 5): 8 rows of 8 keys, oric.h's
 * ORIC_KEY_* (row * 8 + column). The ROM puts a row on PB0-PB2 and drives
 * columns by 0 bits in the AY's port A; PB3 reads 1 while a key down in that
 * row sits in a driven column (several columns: any of them).
 *
 * Keys come from other tasks (the board's keyboards: atomic bits) and from
 * typed text (the emulation task: a key held for HOLD_FRAMES, its SHIFT or
 * CTRL from a frame before, then all let go for GAP_FRAMES; the ROM scans
 * every 30 ms, so a key is seen twice and its release once). A character's
 * key comes from the ROM's own key table (build_map(): the language ROMs'
 * layouts, 1.0's at $FF70), 1.1's keys for a ROM without one. Letters follow
 * BASIC's CAPS ($020C, on at reset): with it on a capital is the plain key
 * and a small letter isn't typed as such (the ROM makes every letter a
 * capital then: CTRL-T turns CAPS off). After a RETURN the next key waits
 * until BASIC waits for one: it empties the key buffer ($02DF) on its way
 * back to "Ready", and a key typed while a command still ran was lost.
 * For BASIC 1.0 and 1.1, check the line editor and its key reader at a
 * frame's end. Other ROMs get RET_OTHER frames.
 */
#include <string.h>
#include "oric_internal.h"

#define HOLD_FRAMES     3               /* a typed key down: two scans */
#define GAP_FRAMES      2               /* ... then up: a scan */
#define RET_MIN         3               /* after a RETURN: BASIC waits for a key again */
#define RET_MAX         250
#define RET_OTHER       25

enum { PLAIN, SHIFT, CTRL };

typedef struct {
    uint8_t key, how;
} typed_t;

static volatile uint8_t s_matrix[8];    /* the board's keys: a row's columns, 1 down */
static uint8_t s_typed[8];              /* typed keys down, the emulation task's */
/* The text to type: oric_type() adds at s_in, the emulation types from
 * s_out (counts that run on)
 */
#define TEXT_MAX        1024            /* power of two */
static char s_text[TEXT_MAX];
static uint32_t s_in, s_out;
static int s_t;                         /* frames into the character being typed */
static int s_lead;                      /* 1: its modifier went down a frame before it */
static typed_t s_char;
static int s_after_return;              /* frames since a typed RETURN was let go (0: none) */

typedef struct {
    uint16_t editor, reader, vector;
} basic_input_t;

static const basic_input_t *s_input;

/* The ROM's key table (docs 5.1): 64 codes unshifted, then 64 with SHIFT,
 * at column * 8 + row; the small letters have bit 7 set (CAPS's mask),
 * the shifted half their capitals. BASIC 1.1 and its language versions
 * (uk, fr, de, es, se: their own layouts) have it at $FF78, 1.0 at $FF70;
 * a table is taken where RETURN ($0D) and SPACE sit in their places
 */
static const uint8_t *rom_key_table(void)
{
    static const uint16_t at[] = { 0xFF78, 0xFF70 };
    if (oric.rom == NULL) {
        return NULL;
    }
    for (size_t i = 0; i < sizeof(at) / sizeof(at[0]); i++) {
        const uint8_t *t = oric.rom + (at[i] - 0xC000);
        if (t[5 * 8 + 7] == 0x0D && t[0 * 8 + 4] == ' ') {
            return t;
        }
    }
    return NULL;
}

/* Characters to keys: bit 7 known, bit 6 with SHIFT, bits 0-5 the key */
static uint8_t s_map[128];

static void build_map(void)
{
    memset(s_map, 0, sizeof(s_map));
    const uint8_t *t = rom_key_table();
    if (t == NULL) {
        return;                         /* (the fixed table: for_char()) */
    }
    for (int half = 1; half >= 0; half--) {         /* the unshifted codes win */
        for (int i = 63; i >= 0; i--) {
            uint8_t c = t[half * 64 + i] & 0x7F;
            if (c != 0) {
                s_map[c] = (uint8_t)(0x80 | (half ? 0x40 : 0) | ((i % 8) * 8 + i / 8));
            }
        }
    }
}

/* Every character the Atmos's keys make (its key caps: docs 5.1): ROMs
 * whose key table isn't found
 */
static bool fixed_char(char ch, typed_t *t)
{
    static const struct {
        char c;
        uint8_t key, how;
    } table[] = {
        { ' ', ORIC_KEY_SPACE, PLAIN }, { '\n', ORIC_KEY_RETURN, PLAIN },
        { '0', ORIC_KEY_0, PLAIN }, { '1', ORIC_KEY_1, PLAIN }, { '2', ORIC_KEY_2, PLAIN }, { '3', ORIC_KEY_3, PLAIN },
        { '4', ORIC_KEY_4, PLAIN }, { '5', ORIC_KEY_5, PLAIN }, { '6', ORIC_KEY_6, PLAIN }, { '7', ORIC_KEY_7, PLAIN },
        { '8', ORIC_KEY_8, PLAIN }, { '9', ORIC_KEY_9, PLAIN },
        { ')', ORIC_KEY_0, SHIFT }, { '!', ORIC_KEY_1, SHIFT }, { '@', ORIC_KEY_2, SHIFT }, { '#', ORIC_KEY_3, SHIFT },
        { '$', ORIC_KEY_4, SHIFT }, { '%', ORIC_KEY_5, SHIFT }, { '^', ORIC_KEY_6, SHIFT }, { '&', ORIC_KEY_7, SHIFT },
        { '*', ORIC_KEY_8, SHIFT }, { '(', ORIC_KEY_9, SHIFT },
        { '-', ORIC_KEY_MINUS, PLAIN }, { '=', ORIC_KEY_EQUALS, PLAIN }, { '+', ORIC_KEY_EQUALS, SHIFT },
        { '\\', ORIC_KEY_BACKSLASH, PLAIN }, { '|', ORIC_KEY_BACKSLASH, SHIFT },
        { '[', ORIC_KEY_LBRACKET, PLAIN }, { '{', ORIC_KEY_LBRACKET, SHIFT },
        { ']', ORIC_KEY_RBRACKET, PLAIN }, { '}', ORIC_KEY_RBRACKET, SHIFT },
        { ';', ORIC_KEY_SEMICOLON, PLAIN }, { ':', ORIC_KEY_SEMICOLON, SHIFT },
        { '\'', ORIC_KEY_QUOTE, PLAIN }, { '"', ORIC_KEY_QUOTE, SHIFT },
        { ',', ORIC_KEY_COMMA, PLAIN }, { '<', ORIC_KEY_COMMA, SHIFT },
        { '.', ORIC_KEY_PERIOD, PLAIN }, { '>', ORIC_KEY_PERIOD, SHIFT },
        { '/', ORIC_KEY_SLASH, PLAIN }, { '?', ORIC_KEY_SLASH, SHIFT },
        { 0x1B, ORIC_KEY_ESC, PLAIN }, { 0x7F, ORIC_KEY_DEL, PLAIN }, { 0x08, ORIC_KEY_LEFT, PLAIN },
    };
    static const uint8_t letters[26] = {
        ORIC_KEY_A, ORIC_KEY_B, ORIC_KEY_C, ORIC_KEY_D, ORIC_KEY_E, ORIC_KEY_F, ORIC_KEY_G, ORIC_KEY_H,
        ORIC_KEY_I, ORIC_KEY_J, ORIC_KEY_K, ORIC_KEY_L, ORIC_KEY_M, ORIC_KEY_N, ORIC_KEY_O, ORIC_KEY_P,
        ORIC_KEY_Q, ORIC_KEY_R, ORIC_KEY_S, ORIC_KEY_T, ORIC_KEY_U, ORIC_KEY_V, ORIC_KEY_W, ORIC_KEY_X,
        ORIC_KEY_Y, ORIC_KEY_Z,
    };
    /* CAPS: $020C is a mask on the key table's bit 7 (small letters):
     * $FF on, $7F off (ROM $F50C)
     */
    bool caps = (oric.ram[0x020C] & 0x80) != 0;
    if (ch >= 'A' && ch <= 'Z') {
        t->key = letters[ch - 'A'];
        t->how = caps ? PLAIN : SHIFT;
        return true;
    }
    if (ch >= 'a' && ch <= 'z') {
        t->key = letters[ch - 'a'];
        t->how = PLAIN;
        return true;
    }
    for (size_t i = 0; i < sizeof(table) / sizeof(table[0]); i++) {
        if (table[i].c == ch) {
            t->key = table[i].key;
            t->how = table[i].how;
            return true;
        }
    }
    if (ch == '\r') {
        t->key = ORIC_KEY_RETURN;
        t->how = PLAIN;
        return true;
    }
    if (ch >= 1 && ch <= 26) {          /* the other control codes: CTRL and the letter (CTRL-T: CAPS) */
        t->key = letters[ch - 1];
        t->how = CTRL;
        return true;
    }
    return false;
}

bool oric_keyboard_sense(uint8_t row, uint8_t columns)
{
    row &= 7;
    return ((s_matrix[row] | s_typed[row]) & (uint8_t)~columns) != 0;
}

static inline void set_bit(uint8_t *m, int key, bool down)
{
    if (down) {
        m[key / 8] |= 1 << (key % 8);
    } else {
        m[key / 8] &= ~(1 << (key % 8));
    }
}

void oric_key(int key, bool down)
{
    if (key < 0 || key >= ORIC_KEYS) {
        return;
    }
    uint8_t bit = 1 << (key % 8);
    if (down) {
        __atomic_fetch_or(&s_matrix[key / 8], bit, __ATOMIC_RELAXED);
    } else {
        __atomic_fetch_and(&s_matrix[key / 8], (uint8_t)~bit, __ATOMIC_RELAXED);
    }
}

/* A character's key and modifier, by the ROM's table when it has one */
static bool for_char(char ch, typed_t *t)
{
    if (!(s_map['a'] & 0x80)) {
        return fixed_char(ch, t);
    }
    unsigned c = (unsigned char)ch;
    bool caps = (oric.ram[0x020C] & 0x80) != 0;     /* $FF on, $7F off */
    if (c >= 'A' && c <= 'Z' && (s_map[c + 32] & 0x80)) {
        t->key = s_map[c + 32] & 0x3F;
        t->how = caps ? PLAIN : SHIFT;
        return true;
    }
    if (c == '\n' || c == '\r') {
        c = 0x0D;
    }
    if (c < 128 && (s_map[c] & 0x80)) {
        t->key = s_map[c] & 0x3F;
        t->how = (s_map[c] & 0x40) ? SHIFT : PLAIN;
        return true;
    }
    if (c >= 1 && c <= 26 && (s_map['a' + c - 1] & 0x80)) {     /* CTRL and the letter (CTRL-T: CAPS) */
        t->key = s_map['a' + c - 1] & 0x3F;
        t->how = CTRL;
        return true;
    }
    return false;
}

/* Both BASIC versions read the same key buffer, through different
 * routines. BASIC 1.1 calls its reader through a page-2 vector.
 */
static const basic_input_t *find_basic_input(void)
{
    static const basic_input_t inputs[] = {
        { 0xC5E8, 0xEB78, 0x023B },     /* 1.1 */
        { 0xC5F8, 0xE905, 0 },          /* 1.0 */
    };
    static const uint8_t code[] = { 0xAD, 0xDF, 0x02, 0x10 };
    for (size_t i = 0; i < sizeof(inputs) / sizeof(inputs[0]); i++) {
        if (memcmp(oric.rom + (inputs[i].reader - 0xC000), code, sizeof(code)) == 0) {
            return &inputs[i];
        }
    }
    return NULL;
}

void oric_keyboard_reset(void)
{
    build_map();
    s_input = find_basic_input();
    memset(s_typed, 0, sizeof(s_typed));
    __atomic_store_n(&s_out, __atomic_load_n(&s_in, __ATOMIC_ACQUIRE), __ATOMIC_RELEASE);
    s_t = 0;
    s_after_return = 0;
}

static bool basic_waits(void)
{
    if (!s_input) {
        return s_after_return >= RET_OTHER;
    }
    uint16_t pc = oric.cpu.pc;
    bool editor = pc >= s_input->editor && pc <= s_input->editor + 3;
    bool reader = pc >= s_input->reader && pc <= s_input->reader + 0x10;
    bool vector = s_input->vector && pc >= s_input->vector && pc <= s_input->vector + 2;
    return s_after_return >= RET_MAX || (s_after_return >= RET_MIN && (editor || reader || vector));
}

bool oric_type(const char *text)
{
    uint32_t in = s_in;
    for (; *text && in - __atomic_load_n(&s_out, __ATOMIC_ACQUIRE) < TEXT_MAX; text++) {
        s_text[in++ % TEXT_MAX] = *text;
    }
    __atomic_store_n(&s_in, in, __ATOMIC_RELEASE);
    return *text == 0;
}

bool oric_typing(void)
{
    return __atomic_load_n(&s_in, __ATOMIC_ACQUIRE) != __atomic_load_n(&s_out, __ATOMIC_ACQUIRE);
}

/* A character done: the next */
static void next_char(void)
{
    __atomic_store_n(&s_out, s_out + 1, __ATOMIC_RELEASE);
}

/* Once a frame, in the emulation task. A character's SHIFT or CTRL goes
 * down a frame before its key: together, a scan under way could see the
 * key (column 2, say) after it had passed the modifiers' column 4 (the
 * ROM scans columns 7 down to 0), and ':' came out as ';'.
 */
void oric_keyboard_frame(void)
{
    uint32_t in = __atomic_load_n(&s_in, __ATOMIC_ACQUIRE);
    if (s_out == in) {
        return;
    }
    if (s_after_return) {
        if (!basic_waits()) {
            s_after_return++;
            return;
        }
        s_after_return = 0;
    }
    if (s_t == 0) {
        while (s_out != in && !for_char(s_text[s_out % TEXT_MAX], &s_char)) {
            next_char();                /* nothing types it */
        }
        if (s_out == in) {
            return;
        }
        s_lead = s_char.how != PLAIN;
        if (s_char.how == SHIFT) {
            set_bit(s_typed, ORIC_KEY_LSHIFT, true);
        } else if (s_char.how == CTRL) {
            set_bit(s_typed, ORIC_KEY_CTRL, true);
        }
    }
    if (s_t == s_lead) {
        set_bit(s_typed, s_char.key, true);
    }
    if (s_t == s_lead + HOLD_FRAMES) {
        memset(s_typed, 0, sizeof(s_typed));        /* let go */
    }
    if (++s_t >= s_lead + HOLD_FRAMES + GAP_FRAMES) {
        s_t = 0;
        if (s_char.key == ORIC_KEY_RETURN) {
            s_after_return = 1;
        }
        next_char();
    }
}

/* The keys down now, a row's columns a byte (the board's and typed ones) */
void oric_keys_down(uint8_t rows[8])
{
    for (int r = 0; r < 8; r++) {
        rows[r] = s_matrix[r] | s_typed[r];
    }
}
