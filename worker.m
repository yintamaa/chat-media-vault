// launchd starts this dedicated app so macOS can attribute container access to Chat Media Vault.
#import <Foundation/Foundation.h>

int main(void) {
    @autoreleasepool {
        NSString *home = NSHomeDirectory();
        NSString *state = [home stringByAppendingPathComponent:@"Library/Application Support/ChatMediaArchive"];
        NSTask *task = [[NSTask alloc] init];
        task.executableURL = [NSURL fileURLWithPath:@"/usr/bin/python3"];
        task.arguments = @[@"-B", [state stringByAppendingPathComponent:@"rotate.py"], @"scheduled"];
        NSError *error = nil;
        if (![task launchAndReturnError:&error]) {
            NSLog(@"Could not start archive worker: %@", error.localizedDescription);
            return 1;
        }
        [task waitUntilExit];
        return task.terminationStatus;
    }
}
