      * invoice.cbl -- cobcov's demo: price an order for a customer tier.
      *   cobcov run examples/invoice.cbl
      *   cobcov cutlass examples/invoice.cut
      *   cobcov report
       IDENTIFICATION DIVISION.
       PROGRAM-ID. INVOICE.
       DATA DIVISION.
       WORKING-STORAGE SECTION.
       01 WS-TIER           PIC X     VALUE "G".
          88 TIER-GOLD                VALUE "G".
          88 TIER-SILVER              VALUE "S".
          88 TIER-BRONZE              VALUE "B".
       01 WS-I              PIC 9(2)  VALUE 0.
       01 WS-LINES          PIC 9(2)  VALUE 3.
       01 WS-ORDER.
          05 WS-QTY         PIC 9(3)  OCCURS 10.
          05 WS-PRICE       PIC 9(5)V99 OCCURS 10.
       01 WS-SUBTOTAL       PIC 9(7)V99 VALUE 0.
       01 WS-DISCOUNT-PCT   PIC 9(2)  VALUE 0.
       01 WS-DISCOUNT       PIC 9(7)V99 VALUE 0.
       01 WS-SHIPPING       PIC 9(3)V99 VALUE 0.
       01 WS-TOTAL          PIC 9(7)V99 VALUE 0.
       PROCEDURE DIVISION.
       MAIN.
           MOVE 2 TO WS-QTY(1)
           MOVE 19.99 TO WS-PRICE(1)
           MOVE 1 TO WS-QTY(2)
           MOVE 250.00 TO WS-PRICE(2)
           MOVE 10 TO WS-QTY(3)
           MOVE 1.50 TO WS-PRICE(3)
           PERFORM PRICE-ORDER
           DISPLAY "subtotal " WS-SUBTOTAL
           DISPLAY "discount " WS-DISCOUNT
           DISPLAY "shipping " WS-SHIPPING
           DISPLAY "total    " WS-TOTAL
           STOP RUN.
       PRICE-ORDER.
           PERFORM ADD-LINES
           PERFORM APPLY-DISCOUNT
           PERFORM ADD-SHIPPING
           COMPUTE WS-TOTAL = WS-SUBTOTAL - WS-DISCOUNT + WS-SHIPPING.
       ADD-LINES.
           MOVE 0 TO WS-SUBTOTAL
           PERFORM VARYING WS-I FROM 1 BY 1 UNTIL WS-I > WS-LINES
               COMPUTE WS-SUBTOTAL = WS-SUBTOTAL
                   + WS-QTY(WS-I) * WS-PRICE(WS-I)
           END-PERFORM.
       APPLY-DISCOUNT.
           EVALUATE TRUE
               WHEN TIER-GOLD
                   MOVE 15 TO WS-DISCOUNT-PCT
               WHEN TIER-SILVER
                   MOVE 10 TO WS-DISCOUNT-PCT
               WHEN TIER-BRONZE
                   MOVE 5 TO WS-DISCOUNT-PCT
               WHEN OTHER
                   MOVE 0 TO WS-DISCOUNT-PCT
           END-EVALUATE
           COMPUTE WS-DISCOUNT = WS-SUBTOTAL * WS-DISCOUNT-PCT / 100.
       ADD-SHIPPING.
           IF WS-SUBTOTAL - WS-DISCOUNT >= 100
               MOVE 0 TO WS-SHIPPING
           ELSE
               MOVE 7.50 TO WS-SHIPPING
           END-IF.
       REFUND-ORDER.
           COMPUTE WS-TOTAL = 0 - WS-TOTAL.
