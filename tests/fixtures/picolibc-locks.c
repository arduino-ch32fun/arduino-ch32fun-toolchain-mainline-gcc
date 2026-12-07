/* Link-test fixture only: records callbacks; does not synchronize threads. */
#include <sys/lock.h>
struct __lock { unsigned depth; };
struct __lock __lock___libc_recursive_mutex;
static struct __lock stream_lock;
volatile unsigned test_lock_calls;
void __retarget_lock_init(_LOCK_T *lock) { *lock = &stream_lock; ++test_lock_calls; }
void __retarget_lock_init_recursive(_LOCK_T *lock) { __retarget_lock_init(lock); }
void __retarget_lock_close(_LOCK_T lock) { (void)lock; ++test_lock_calls; }
void __retarget_lock_close_recursive(_LOCK_T lock) { __retarget_lock_close(lock); }
void __retarget_lock_acquire(_LOCK_T lock) { ++lock->depth; ++test_lock_calls; }
void __retarget_lock_acquire_recursive(_LOCK_T lock) { __retarget_lock_acquire(lock); }
void __retarget_lock_release(_LOCK_T lock) { --lock->depth; ++test_lock_calls; }
void __retarget_lock_release_recursive(_LOCK_T lock) { __retarget_lock_release(lock); }
