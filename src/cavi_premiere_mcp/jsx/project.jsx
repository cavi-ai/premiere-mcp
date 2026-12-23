// Open, create, save or close a project. A project already open at the same path is closed first
// because Premiere stalls on a second one at that path.
// Input: {action: open|new|save|close, path, replace, save, close_others}; close_others closes every other
// open project unsaved after open or new; save with path saves the active project as that file.
function projectAt(path) {
    for (var i = 0; i < app.projects.numProjects; i++) {
        if (sameFile(app.projects[i].path, path)) {
            return app.projects[i];
        }
    }
    return null;
}

function closeOthers(path) {
    for (var i = app.projects.numProjects - 1; i >= 0; i--) {
        if (!sameFile(app.projects[i].path, path)) {
            app.projects[i].closeDocument(0, 0);
        }
    }
}

function run(A, report) {
    if (A.action === "open") {
        closeAt(A.path);
        // No conversion, locate-file or warning dialog: a modal dialog stops every later call.
        if (!app.openDocument(A.path, true, true, true, true)) {
            fail("Premiere could not open " + A.path);
        }
        if (A.close_others) {
            closeOthers(A.path);
        }
    } else if (A.action === "new") {
        var openProject = projectAt(A.path);
        if (!A.replace && (openProject || new File(A.path).exists)) {
            fail("Already exists (pass replace=true): " + A.path);
        }
        if (openProject) {
            // Keep edits in the existing file if removal fails after closing it.
            if (openProject.save() !== 0) {
                fail("Premiere could not save " + A.path + " before replacing it");
            }
            openProject.closeDocument(0, 0);
            if (projectAt(A.path)) {
                fail("Premiere could not close " + A.path + " before replacing it");
            }
        }
        var target = new File(A.path);
        if (A.replace && target.exists && !target.remove()) {
            fail("Could not replace " + A.path);
        }
        if (!app.newProject(A.path)) {
            fail("Premiere could not create " + A.path);
        }
        if (A.close_others) {
            closeOthers(A.path);
        }
    } else if (A.action === "save") {
        if (!app.project) {
            fail("No project is open");
        }
        if (A.path) {
            // Save as: Premiere opens the project at the new path and closes the one at the old path.
            if (sameFile(app.project.path, A.path)) {
                fail("The active project is at " + A.path + "; save without path");
            }
            if (projectAt(A.path)) {
                fail("Another open project is at " + A.path);
            }
            if (new File(A.path).exists) {
                if (!A.replace) {
                    fail("Already exists (pass replace=true): " + A.path);
                }
                if (!new File(A.path).remove()) {
                    fail("Could not replace " + A.path);
                }
            }
            report.saved_from = app.project.path;
            if (!app.project.saveAs(A.path)) {
                fail("Premiere could not save the project as " + A.path);
            }
        } else {
            app.project.save();
        }
    } else if (A.action === "close") {
        if (!app.project) {
            fail("No project is open");
        }
        report.closed = app.project.path;
        app.project.closeDocument(A.save ? 1 : 0, 0);
    } else {
        fail("Unknown action " + A.action);
    }
    report.open = app.projects.numProjects;
    report.project = app.project ? app.project.path : null;
    report.name = app.project ? app.project.name : null;
    report.sequences = app.project ? app.project.sequences.numSequences : 0;
}
