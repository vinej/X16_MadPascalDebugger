// =====================================================================
// bounce.pas -- the Pascal port of x16_library's examples\bounce.asm.
// =====================================================================
// A green 16x16 sprite bounces around the 640x480 display, frame-locked
// to VSYNC. A PSG blip fires on every wall bounce and decays over ~15
// frames. A target box is outlined in text near the middle; while the
// sprite overlaps it, "HIT" shows top-left, otherwise "---".
//
// The difference from bounce.asm: the game logic (position, velocity,
// wall bounce, AABB overlap) is plain Pascal here -- which is the whole
// point of the binding -- while every hardware touch goes through
// x16_library: VERA, SPRITE, PALETTE, IRQ, INPUT, SCREEN and PSG.
//
//   .\build.ps1 -Source examples\bounce.pas `
//       -Modules VERA,SPRITE,PALETTE,IRQ,INPUT,SCREEN,PSG -Run
//
// Press any key to stop. Needs real VSYNC, so run it windowed (-Run),
// not headless (-Testbench): under -testbench vsync_wait never returns.
// =====================================================================
program bounce;

uses crt, x16vera, x16sprite, x16palette, x16irq, x16input, x16screen, x16psg;

const
    // Sprite image sits at VRAM $13000 (the KERNAL's sprite area).
    //   addr-high = A16(=1) | (increment 1 << 4) = $11
    SPR_L   = $00;
    SPR_M   = $30;
    SPR_H   = $11;

    PLAY_W  = 640;
    PLAY_H  = 480;
    SPR_PX  = 16;                 // sprite size in pixels

    // Target box in display pixels, aligned to the 8x8 text grid.
    BOX_X   = 304;   BOX_Y = 200;
    BOX_W   = 80;    BOX_H = 80;
    BOX_COL = BOX_X div 8;  BOX_ROW  = BOX_Y div 8;   // 38, 25
    BOX_CW  = BOX_W div 8;  BOX_CH   = BOX_H div 8;    // 10, 10

    // Library constant values, mirrored for use in Pascal expressions.
    SPRITE_Z_FRONT_V = $0C;       // %00001100
    PSG_WAVE_PULSE_V = $00;
    PSG_PAN_BOTH_V   = $C0;       // %11000000

    BLIP_VOICE  = 0;
    BLIP_FREQ   = 2362;           // ~880 Hz
    BLIP_FRAMES = 15;

var
    x, y, vx, vy: integer;        // signed: position and velocity (px/frame)
    blip: byte;                   // frames left in the PSG envelope
    hit: boolean;

// --- paint the 16x16 sprite image solid colour 2 ---------------------
procedure BuildSpriteImage;
begin
    VeraSetAddr0(SPR_L, SPR_M, SPR_H);
    VeraFill(2, SPR_PX * SPR_PX);         // 256 pixels
end;

// --- outline the collision target in text cells ----------------------
procedure DrawBox;
var
    c, r: byte;
begin
    for c := 0 to BOX_CW - 1 do begin
        ScreenLocate(BOX_ROW, BOX_COL + c);              ScreenChar(ord('#'));
        ScreenLocate(BOX_ROW + BOX_CH - 1, BOX_COL + c); ScreenChar(ord('#'));
    end;
    for r := 0 to BOX_CH - 1 do begin
        ScreenLocate(BOX_ROW + r, BOX_COL);              ScreenChar(ord('#'));
        ScreenLocate(BOX_ROW + r, BOX_COL + BOX_CW - 1); ScreenChar(ord('#'));
    end;
end;

// --- PSG bounce blip with a per-frame volume decay -------------------
procedure StartBlip;
begin
    PsgFreq(BLIP_VOICE, BLIP_FREQ);
    PsgWave(BLIP_VOICE, PSG_WAVE_PULSE_V, 32);   // 50% duty square
    blip := BLIP_FRAMES;
end;

procedure UpdateBlip;
begin
    if blip > 0 then begin
        dec(blip);
        PsgVol(BLIP_VOICE, blip * 4, PSG_PAN_BOTH_V);   // linear decay
    end else
        PsgVol(BLIP_VOICE, 0, PSG_PAN_BOTH_V);
end;

// --- advance and bounce off the walls --------------------------------
procedure MoveSprite;
begin
    // $break     <- source-embedded breakpoint: the debugger arms this
    //               automatically at launch (disable with launch.json
    //               "syncBreakpoints": false). See README.
    x := x + vx;
    if x < 0 then begin
        x := 0;  vx := -vx;  StartBlip;
    end else if x > PLAY_W - SPR_PX then begin
        x := PLAY_W - SPR_PX;  vx := -vx;  StartBlip;
    end;

    y := y + vy;
    if y < 0 then begin
        y := 0;  vy := -vy;  StartBlip;
    end else if y > PLAY_H - SPR_PX then begin
        y := PLAY_H - SPR_PX;  vy := -vy;  StartBlip;
    end;
end;

// --- axis-aligned overlap with the target box ------------------------
function Overlap: boolean;
begin
    Overlap := (x < BOX_X + BOX_W) and (x + SPR_PX > BOX_X) and
               (y < BOX_Y + BOX_H) and (y + SPR_PX > BOX_Y);
end;

begin
    ScreenCls;
    BuildSpriteImage;
    SpriteInitAll;

    PalSet(2, $F0, $00);          // palette entry 2 = bright green

    SpriteImage(0, SPR_L, SPR_M, SPR_H, $80);   // $80 = SPRITE_MODE_8BPP
    SpriteSize(0, 1, 1, 0);                      // 1 = SPRITE_SIZE_16, paloff 0
    SpriteFlags(0, SPRITE_Z_FRONT_V);
    SpritesOn;

    DrawBox;
    PsgInit;
    IrqInstall;

    x := 64;  y := 48;
    vx := 3;  vy := 2;
    blip := 0;

    repeat
        VsyncWait;                // exactly 60 Hz
        MoveSprite;
        SpritePos(0, x, y);

        hit := Overlap;
        ScreenLocate(0, 0);
        if hit then ScreenPut('HIT') else ScreenPut('---');

        UpdateBlip;
    until KeyGet <> 0;

    IrqRemove;
    PsgInit;                      // silence
    SpritesOff;
    ScreenCls;
end.
