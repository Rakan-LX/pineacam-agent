#pragma once

#define RTLD_NOLOAD 4
#define RTLD_NOW 2

void *dlopen(const char *filename, int flags);
void *dlsym(void *handle, const char *symbol);
int dlclose(void *handle);
