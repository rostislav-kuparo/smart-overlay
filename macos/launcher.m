// Smart Overlay.app: запускает Python из .venv и живёт, пока он работает.
//
// Обычный скрипт с exec не подходит: macOS выдаёт разрешения («Запись экрана и системного звука») программе,
// запущенной из Finder, а после exec ею оказался бы сам интерпретатор. В настройках он был бы показан как «python3.12»,
// и разрешение получил бы любой скрипт с этим интерпретатором. Дочерний процесс наследует разрешения этой программы.
//
// Значок в Dock тоже её: щелчок по нему открывает настройки, а выход отсюда закрывает и Python.

#import <Cocoa/Cocoa.h>

@interface Launcher : NSObject <NSApplicationDelegate>
@end

@implementation Launcher {
    NSTask *_app;
}

- (NSTask *)taskWithArguments:(NSArray<NSString *> *)arguments {
    NSString *root = [NSBundle.mainBundle objectForInfoDictionaryKey:@"SmartOverlayRoot"];
    NSTask *task = [NSTask new];
    task.executableURL = [NSURL fileURLWithPath:[root stringByAppendingPathComponent:@".venv/bin/python"]];
    task.currentDirectoryURL = [NSURL fileURLWithPath:root];
    task.arguments = [@[@"-m", @"smart_overlay"] arrayByAddingObjectsFromArray:arguments];
    return task;
}

// Без меню не работает ⌘Q, пока программа активна
- (void)buildMenu {
    NSString *language = NSLocale.preferredLanguages.firstObject;
    NSString *quit = [language hasPrefix:@"ru"]   ? @"Завершить Smart Overlay"
                     : [language hasPrefix:@"uk"] ? @"Вийти зі Smart Overlay"
                                                  : @"Quit Smart Overlay";
    NSMenu *menu = [NSMenu new];
    [menu addItemWithTitle:quit action:@selector(terminate:) keyEquivalent:@"q"];
    NSMenuItem *item = [NSMenuItem new];
    item.submenu = menu;
    NSApp.mainMenu = [NSMenu new];
    [NSApp.mainMenu addItem:item];
}

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    [self buildMenu];
    _app = [self taskWithArguments:@[]];
    _app.terminationHandler = ^(NSTask *task) {
        dispatch_async(dispatch_get_main_queue(), ^{ [NSApp terminate:nil]; });
    };
    NSError *error = nil;
    if (![_app launchAndReturnError:&error]) {
        NSAlert *alert = [NSAlert new];
        alert.messageText = @"Smart Overlay";
        alert.informativeText = [NSString stringWithFormat:@"%@\n\nRun ./install.sh again.", error.localizedDescription];
        [alert runModal];
        [NSApp terminate:nil];
    }
}

// Щелчок по значку в Dock или повторный запуск: Python найдёт работающую копию и попросит её открыть настройки
- (BOOL)applicationShouldHandleReopen:(NSApplication *)sender hasVisibleWindows:(BOOL)flag {
    if (_app.isRunning) {
        [[self taskWithArguments:@[@"--settings"]] launchAndReturnError:nil];
    }
    return NO;
}

- (void)applicationWillTerminate:(NSNotification *)notification {
    if (_app.isRunning) {
        [_app terminate];
    }
}

@end

int main(void) {
    @autoreleasepool {
        NSApplication *app = NSApplication.sharedApplication;
        Launcher *launcher = [Launcher new];
        app.delegate = launcher;
        // Без этого SIGTERM убил бы программу сразу, и Python остался бы работать
        signal(SIGTERM, SIG_IGN);
        dispatch_source_t term = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGTERM, 0, dispatch_get_main_queue());
        dispatch_source_set_event_handler(term, ^{ [NSApp terminate:nil]; });
        dispatch_resume(term);
        [app run];
    }
    return 0;
}
