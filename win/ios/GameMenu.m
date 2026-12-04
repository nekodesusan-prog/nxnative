// The in-game menu for the Windows build: an Objective-C port of dm/ios/Sources/GameMenu.swift (no Swift toolchain here). The gamepad's menu button opens it (DmGamepad.m):
// Take Screenshot, the controller layout, then the settings the running game takes at once (front_ios.m dm_setting_live), grouped as on the settings screen. A pick is saved as
// Play saves it (win/ios/Launcher.m choose); a setting an env file fixes is shown, not changed. Not ported: the prewarm-upload toggle (PrewarmUpload.swift; win/ios/PrewarmUpload.m).
#import <UIKit/UIKit.h>
#include <math.h>
#include <stdlib.h>
#include "DmGameMenu.h"

@class DmLauncherModel, DmSetting;
extern DmLauncherModel *dm_launcher_model;   // win/ios/Launcher.m; nil in an app without a launcher: the menu has the layout and the screenshot only

// The model's interface as Launcher.m defines it (only what the menu uses)
@interface DmSetting : NSObject
@property (copy) NSString *env, *kind, *label, *note, *def, *on, *off;
@property double min, max, step; @property BOOL hasMin, hasMax, hasStep;
- (NSString *)onValue; - (NSString *)offValue; - (BOOL)accepts:(NSString *)v;
@end
@interface DmLauncherModel : NSObject
@property (strong) NSArray<NSString *> *sections;
@property (strong) NSSet<NSString *> *fromFile;
@property (strong) NSMutableDictionary<NSString *, NSString *> *values;
- (NSArray<DmSetting *> *)inSection:(NSString *)sec;
- (NSArray<NSArray<NSString *> *> *)offered:(DmSetting *)s;
- (NSString *)rangeLabel:(DmSetting *)s value:(double)v;
- (void)choose:(DmSetting *)s value:(NSString *)v;
@end

// Front ends supply DM_GAME_MENU_TEXT, one line per label in this order (GameMenu.swift GameMenuText)
enum { T_MORE_SETTINGS, T_CONTROLLER_LAYOUT, T_TAP, T_FIXED, T_SCREENSHOT };
static NSString *text(int label) {
    static NSString *const english[] = {@"More settings on the start screen", @"Controller layout", @"Tap", @"Set in env.txt", @"Take Screenshot"};
    const char *p = getenv("DM_GAME_MENU_TEXT");
    NSArray *lines = [[@(p ?: "") stringByReplacingOccurrencesOfString:@"\\n" withString:@"\n"] componentsSeparatedByString:@"\n"];
    if (label < (int)lines.count) {
        NSString *t = [lines[label] stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
        if (t.length) return t;
    }
    return english[label];
}

static UIMenuElement *choice_row(DmLauncherModel *m, DmSetting *s) {
    NSString *now = m.values[s.env] ?: s.def; BOOL fixed = [m.fromFile containsObject:s.env];
    UIMenuElementAttributes attr = fixed ? UIMenuElementAttributesDisabled : 0;
    void (^pick)(NSString *) = ^(NSString *v) { [m choose:s value:v]; dm_setting_live(s.env.UTF8String, v.UTF8String); };
    if ([s.kind isEqualToString:@"toggle"]) {
        BOOL on = [now isEqualToString:s.onValue];
        UIAction *a = [UIAction actionWithTitle:s.label image:nil identifier:nil handler:^(UIAction *x) { pick(on ? s.offValue : s.onValue); }];
        a.attributes = attr; a.state = on ? UIMenuElementStateOn : UIMenuElementStateOff;
        if (fixed) a.subtitle = text(T_FIXED);
        return a;
    }
    NSArray *options = [m offered:s]; NSString *current = now; NSMutableArray *actions = [NSMutableArray array];
    for (NSArray *o in options) {
        if ([o[0] isEqualToString:now]) current = o[1];
        UIAction *a = [UIAction actionWithTitle:o[1] image:nil identifier:nil handler:^(UIAction *x) { pick(o[0]); }];
        a.attributes = attr; a.state = [o[0] isEqualToString:now] ? UIMenuElementStateOn : UIMenuElementStateOff;
        [actions addObject:a];
    }
    UIMenu *menu = [UIMenu menuWithTitle:s.label image:nil identifier:nil options:UIMenuOptionsSingleSelection children:actions];
    if (fixed) menu.subtitle = [NSString stringWithFormat:@"%@ · %@", current, text(T_FIXED)];
    return menu;
}

static UIMenuElement *range_row(DmLauncherModel *m, DmSetting *s) {
    if (!s.hasMin || !s.hasMax || !isfinite(s.min) || !isfinite(s.max) || s.min > s.max) return nil;
    double step = s.hasStep ? s.step : 0.05;
    if (!isfinite(step) || step <= 0) return nil;
    NSString *now = m.values[s.env] ?: s.def;
    if ([m.fromFile containsObject:s.env]) {
        UIAction *a = [UIAction actionWithTitle:s.label image:nil identifier:nil handler:^(UIAction *x) {}];
        a.attributes = UIMenuElementAttributesDisabled;
        a.subtitle = [NSString stringWithFormat:@"%@ · %@", [s accepts:now] ? [m rangeLabel:s value:now.doubleValue] : now, text(T_FIXED)];
        return a;
    }
    double span = (s.max - s.min) / step;
    long steps = lround(span);
    if (!isfinite(span) || fabs(span - steps) > 1e-6 || steps < 1 || steps > 100) return nil;
    NSMutableArray *actions = [NSMutableArray array];
    for (long i = 0; i <= steps; i++) {
        double n = fmin(s.max, s.min + i * step); if (fabs(n) < 1e-9) n = 0;
        NSString *value = [NSString stringWithFormat:@"%.2f", n];
        UIAction *a = [UIAction actionWithTitle:[m rangeLabel:s value:n] image:nil identifier:nil handler:^(UIAction *x) {
            [m choose:s value:value]; dm_setting_live(s.env.UTF8String, value.UTF8String);
        }];
        a.state = fabs(now.doubleValue - n) < 1e-6 ? UIMenuElementStateOn : UIMenuElementStateOff;
        [actions addObject:a];
    }
    return [UIMenu menuWithTitle:s.label image:nil identifier:nil options:UIMenuOptionsSingleSelection children:actions];
}

static NSArray<UIMenuElement *> *menu_items(void) {
    NSArray *names = @[@"2D", @"3D", text(T_TAP)];
    NSMutableArray *layouts = [NSMutableArray array];
    for (int l = 0; l < 3; l++) {
        if (!dm_pad_layout_offered(l)) continue;
        UIAction *a = [UIAction actionWithTitle:names[l] image:nil identifier:nil handler:^(UIAction *x) { dm_pad_layout_set(l); }];
        a.state = dm_pad_layout() == l ? UIMenuElementStateOn : UIMenuElementStateOff;
        [layouts addObject:a];
    }
    UIMenu *layout = [UIMenu menuWithTitle:text(T_CONTROLLER_LAYOUT) image:nil identifier:nil options:UIMenuOptionsSingleSelection children:layouts];
    NSMutableArray *items = [NSMutableArray array]; BOOL placed = NO;
    DmLauncherModel *m = dm_launcher_model;
    for (NSString *section in m.sections) {
        BOOL controls = [section isEqualToString:@"Controls"];
        NSMutableArray *rows = controls ? [NSMutableArray arrayWithObject:layout] : [NSMutableArray array];
        if (controls) placed = YES;
        for (DmSetting *s in [m inSection:section]) {
            if (!dm_setting_live(s.env.UTF8String, NULL)) continue;
            UIMenuElement *e = ([s.kind isEqualToString:@"choice"] || [s.kind isEqualToString:@"toggle"]) ? choice_row(m, s) : range_row(m, s);
            if (e) [rows addObject:e];
        }
        if (rows.count) [items addObject:[UIMenu menuWithTitle:@"" image:nil identifier:nil options:UIMenuOptionsDisplayInline children:rows]];
    }
    if (!placed) [items insertObject:[UIMenu menuWithTitle:@"" image:nil identifier:nil options:UIMenuOptionsDisplayInline children:@[layout]] atIndex:0];
    UIAction *shot = [UIAction actionWithTitle:text(T_SCREENSHOT) image:[UIImage systemImageNamed:@"camera"] identifier:nil handler:^(UIAction *x) { front_screenshot_take(); }];
    [items insertObject:[UIMenu menuWithTitle:@"" image:nil identifier:nil options:UIMenuOptionsDisplayInline children:@[shot]] atIndex:0];
    return items;
}

void *dm_game_menu(void) {
    NSString *title = dm_launcher_model ? text(T_MORE_SETTINGS) : @"";
    UIDeferredMenuElement *d = [UIDeferredMenuElement elementWithUncachedProvider:^(void (^done)(NSArray<UIMenuElement *> *)) { done(menu_items()); }];   // rebuilt each time it opens
    UIMenu *menu = [UIMenu menuWithTitle:title image:nil identifier:nil options:0 children:@[d]];
    return (__bridge_retained void *)menu;
}
