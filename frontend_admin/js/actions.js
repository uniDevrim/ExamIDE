const dashboardActions = {
    toggleTheme, startExam, pauseExam, resumeExam, confirmEndExam, generateExamJson, addQuestionCard,
    downloadBuilderJson, checkBuilderReferences,
    removeFile: () => removeFile(),
    _pbSetLiveMode, _pbSetHistoryMode, togglePlayback, tmRefreshStats, tmConfirmReset,
    tmCloseNewExamModal, tmConfirmNewExam, tmResumeExam, tmAskNewExam, closeResultModal,
    closeJsonErrorModal: () => closeJsonErrorModal(),
    closeJsonErrorOnBackdrop: (_, event) => closeJsonErrorModal(event),
    closeConfirmModal, endExam, downloadResearchExport, loadResults,
    openResults: () => {
        toggleAccordion('resultsAccordion');
        loadResultSittings();
        loadResults();
    },
    toggleAccordion: element => toggleAccordion(element.dataset.value),
    switchView: element => switchView(element.dataset.value, element),
    removeQuestionCard: element => removeQuestionCard(Number(element.dataset.value)),
    addParameter: element => addParameter(Number(element.dataset.value)),
    addTestCase: element => addTestCase(Number(element.dataset.value)),
    viewResultDetail: element => viewResultDetail(Number(element.dataset.value)),
    playResult: element => playResult(Number(element.dataset.value)),
    removeParameter: element => element.closest('.param-row').remove(),
    removeTestCase: element => element.parentElement.parentElement.remove(),
};

document.addEventListener('click', event => {
    const element = event.target.closest('[data-click], [data-stop]');
    const action = element?.dataset.click;
    if (action && Object.hasOwn(dashboardActions, action)) dashboardActions[action](element, event);
});

document.querySelector('[data-change="examFile"]').addEventListener('change', handleFileSelect);
