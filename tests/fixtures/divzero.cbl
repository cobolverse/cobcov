      * divzero.cbl -- a runtime error part way through: coverage
      * still counts what ran up to it.
       IDENTIFICATION DIVISION.
       PROGRAM-ID. DIVZERO.
       DATA DIVISION.
       WORKING-STORAGE SECTION.
       01 WS-Z       PIC 9(2) VALUE 0.
       01 WS-Q       PIC 9(2) VALUE 0.
       01 WS-R       PIC 9(2) VALUE 0.
       PROCEDURE DIVISION.
       MAIN.
           DISPLAY "before"
           DIVIDE 10 BY WS-Z GIVING WS-Q REMAINDER WS-R
           DISPLAY "after"
           STOP RUN.
