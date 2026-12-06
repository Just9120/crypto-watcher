/* Bounded incremental packet I/O on the caller's SQLite connection. */
#include <stddef.h>
#include "sqlite3ext.h"
SQLITE_EXTENSION_INIT1

#define ARENA_SIZE (1024 * 1024)
#define MAX_PACKET (ARENA_SIZE / 2)

static int coordinate(sqlite3_value **args, int size) {
    return sqlite3_value_type(args[0]) == SQLITE_INTEGER &&
        sqlite3_value_int64(args[0]) > 0 &&
        sqlite3_value_type(args[1]) == SQLITE_INTEGER &&
        sqlite3_value_int64(args[1]) >= 0 &&
        size > 0 && size <= MAX_PACKET &&
        sqlite3_value_int64(args[1]) <= ARENA_SIZE - size;
}

static int open_blob(sqlite3 *db, sqlite3_value *row, int write, sqlite3_blob **blob) {
    int rc = sqlite3_blob_open(db, "main", "market_packet_arenas", "payload",
                              sqlite3_value_int64(row), write, blob);
    if (rc == SQLITE_OK && sqlite3_blob_bytes(*blob) != ARENA_SIZE)
        return SQLITE_CORRUPT;
    return rc;
}

static int close_blob(sqlite3_blob *blob, int rc) {
    int closed = sqlite3_blob_close(blob);
    return rc == SQLITE_OK ? closed : rc;
}

static void read_bytes(sqlite3_context *ctx, int argc, sqlite3_value **args) {
    (void)argc;
    sqlite3_int64 length = sqlite3_value_int64(args[2]);
    if (sqlite3_value_type(args[2]) != SQLITE_INTEGER || length > MAX_PACKET ||
        length <= 0 || !coordinate(args, (int)length)) {
        sqlite3_result_error(ctx, "Invalid packet coordinate", -1);
        return;
    }
    sqlite3_blob *blob = NULL;
    int rc = open_blob(sqlite3_context_db_handle(ctx), args[0], 0, &blob);
    void *output = NULL;
    if (rc == SQLITE_OK) {
        output = sqlite3_malloc((int)length);
        rc = output ? sqlite3_blob_read(blob, output, (int)length, sqlite3_value_int(args[1])) : SQLITE_NOMEM;
    }
    rc = close_blob(blob, rc);
    if (rc != SQLITE_OK) {
        sqlite3_free(output);
        sqlite3_result_error_code(ctx, rc);
        return;
    }
    sqlite3_result_blob(ctx, output, (int)length, sqlite3_free);
}

static int append_position(sqlite3 *db, sqlite3_value **args) {
    sqlite3_stmt *query = NULL;
    int rc = sqlite3_prepare_v2(db, "SELECT used FROM main.market_packet_arenas WHERE id=?", -1, &query, NULL);
    if (rc == SQLITE_OK)
        rc = sqlite3_bind_int64(query, 1, sqlite3_value_int64(args[0]));
    if (rc == SQLITE_OK) {
        rc = sqlite3_step(query);
        if (rc == SQLITE_ROW)
            rc = sqlite3_column_int64(query, 0) == sqlite3_value_int64(args[1]) ? SQLITE_OK : SQLITE_CONSTRAINT;
        else if (rc == SQLITE_DONE)
            rc = SQLITE_CONSTRAINT;
    }
    int finalized = sqlite3_finalize(query);
    return rc == SQLITE_OK ? finalized : rc;
}

static void write_bytes(sqlite3_context *ctx, int argc, sqlite3_value **args) {
    (void)argc;
    sqlite3 *db = sqlite3_context_db_handle(ctx);
    if (sqlite3_get_autocommit(db) || sqlite3_value_type(args[2]) != SQLITE_BLOB) {
        sqlite3_result_error(ctx, "Packet append requires a writer transaction and bytes", -1);
        return;
    }
    int length = sqlite3_value_bytes(args[2]);
    if (!coordinate(args, length)) {
        sqlite3_result_error(ctx, "Invalid packet coordinate", -1);
        return;
    }
    const void *data = sqlite3_value_blob(args[2]);
    if (data == NULL) {
        sqlite3_result_error_nomem(ctx);
        return;
    }
    sqlite3_blob *blob = NULL;
    int rc = append_position(db, args);
    if (rc == SQLITE_OK)
        rc = open_blob(db, args[0], 1, &blob);
    if (rc == SQLITE_OK)
        rc = sqlite3_blob_write(blob, data, length, sqlite3_value_int(args[1]));
    rc = close_blob(blob, rc);
    if (rc == SQLITE_OK)
        sqlite3_result_int(ctx, length);
    else
        sqlite3_result_error_code(ctx, rc);
}

__attribute__((visibility("default")))
int sqlite3_extension_init(sqlite3 *db, char **error, const sqlite3_api_routines *api) {
    (void)error;
    if (api == NULL || (sqlite3_api != NULL && sqlite3_api != api))
        return SQLITE_ERROR;
    if (sqlite3_api == NULL)
        SQLITE_EXTENSION_INIT2(api);
    int flags = SQLITE_UTF8 | SQLITE_DIRECTONLY;
    int rc = sqlite3_create_function_v2(db, "cw_packet_blob_read", 3, flags, NULL, read_bytes, NULL, NULL, NULL);
    if (rc != SQLITE_OK)
        return rc;
    return sqlite3_create_function_v2(db, "cw_packet_blob_write", 3, flags, NULL, write_bytes, NULL, NULL, NULL);
}
