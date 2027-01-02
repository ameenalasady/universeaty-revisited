import React, { useState, useCallback, useEffect, useMemo, ReactNode } from "react";
import CourseSelectionContext from "./courseContext";

interface CourseSelectionProviderProps {
  children: ReactNode;
}

/** The link in a notification has the term and the course */
const getLinkParam = (name: string) => new URLSearchParams(window.location.search).get(name) ?? "";

export const CourseSelectionProvider: React.FC<CourseSelectionProviderProps> = ({ children }) => {
  const [selectedTermState, setSelectedTermState] = useState(() => getLinkParam("term"));
  const [selectedCourseState, setSelectedCourseState] = useState(() => getLinkParam("course"));

  // Another course can be selected next, so the address shouldn't go on naming this one
  useEffect(() => {
    const url = new URL(window.location.href);
    url.searchParams.delete("term");
    url.searchParams.delete("course");
    if (url.href !== window.location.href) window.history.replaceState({}, "", url);
  }, []);

  const setSelectedTerm = useCallback((termId: string) => {
    setSelectedTermState(termId);
    setSelectedCourseState(""); // Reset course when term changes
  }, []);

  const setSelectedCourse = useCallback((courseCode: string) => {
    setSelectedCourseState(courseCode);
  }, []);

  const contextValue = useMemo(
    () => ({
      selectedTerm: selectedTermState,
      selectedCourse: selectedCourseState,
      setSelectedTerm,
      setSelectedCourse,
    }),
    [selectedTermState, selectedCourseState, setSelectedTerm, setSelectedCourse]
  );

  return (
    <CourseSelectionContext.Provider value={contextValue}>
      {children}
    </CourseSelectionContext.Provider>
  );
};
